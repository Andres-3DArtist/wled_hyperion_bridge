"""Coordinator for WLED Hyperion Bridge."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import WLEDClient
from .const import (
    LIVE_OVERRIDE_OFF,
    LIVE_OVERRIDE_UNTIL_REBOOT,
    SOURCE_FREE,
)
from .hyperion import HyperionAPIError, HyperionClient, HyperionConnectionError
from .snapshot import build_restorable_snapshot

_LOGGER = logging.getLogger(__name__)


class WLEDHyperionBridgeCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Coordinate WLED state and configurable realtime sources."""

    def __init__(
        self,
        hass: HomeAssistant,
        clients: list[WLEDClient],
        devices: list[dict[str, Any]],
        store: Store[dict[str, object]],
        name: str,
        update_interval,
        sources: list[dict[str, Any]],
        source_clients: dict[str, HyperionClient | None],
        free_lock: bool = True,
    ) -> None:
        """Initialize coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=name,
            update_interval=update_interval,
        )
        self.clients = clients
        self.devices = devices
        self.store = store
        self.sources = {source["id"]: source for source in sources}
        self.source_clients = dict(source_clients)
        self.source_states: dict[str, dict[str, Any]] = {
            source_id: {"configured": True, "reachable": None, "led": {}}
            for source_id in self.sources
        }
        self.free_lock = bool(free_lock)
        self.active_source = SOURCE_FREE
        self.source_error: str | None = None
        self.saved_snapshots: dict[str, dict[str, Any]] = {}
        self.unreachable: dict[str, str] = {}
        self._sync_lock = asyncio.Lock()
        self._wled_reachable = True

        if not self.sources:
            self.sources["wled"] = {
                "id": "wled",
                "name": "WLED",
                "host": None,
                "port": 0,
                "token": None,
                "instances": [],
            }
            self.source_clients["wled"] = None
            self.source_states["wled"] = {
                "configured": True,
                "reachable": True,
                "led": {},
            }

        self.source_order = list(self.sources)
        self.primary_source_id = self.source_order[0]

    @property
    def sync_enabled(self) -> bool:
        """Return true when the primary source is selected (legacy stores)."""
        return self.active_source == self.primary_source_id

    @property
    def external_error(self) -> str | None:
        """Return the last source error (legacy attribute)."""
        return self.source_error

    def _source_targets(self, source_id: str) -> list[int]:
        """Return target instances for one source."""
        return list(self.sources.get(source_id, {}).get("instances", []))

    def _source_name(self, source_id: str) -> str:
        """Return a human-readable source name."""
        return str(self.sources.get(source_id, {}).get("name", source_id))

    def _source_is_on(self, source_id: str) -> bool:
        """Return true when a source is reachable and any instance is on."""
        if self.source_clients.get(source_id) is None:
            return False
        state = self.source_states.get(source_id, {})
        led = state.get("led")
        return (
            state.get("reachable") is True
            and isinstance(led, dict)
            and any(led.values())
        )

    def _source_is_ready(self, source_id: str) -> bool:
        """Return true when every target instance of a source is on."""
        if self.source_clients.get(source_id) is None:
            return True
        state = self.source_states.get(source_id, {})
        led = state.get("led")
        return (
            state.get("reachable") is True
            and isinstance(led, dict)
            and bool(led)
            and all(led.values())
        )

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch WLED state and reconcile the selected source."""
        results = await asyncio.gather(
            *(client.async_get_state() for client in self.clients),
            return_exceptions=True,
        )
        data: dict[str, dict[str, Any]] = {}
        unreachable: dict[str, str] = {}

        for device, result in zip(self.devices, results, strict=True):
            if isinstance(result, Exception):
                unreachable[device["id"]] = str(result)
                continue
            data[device["id"]] = result

        self.unreachable = unreachable
        self._wled_reachable = not unreachable
        if unreachable:
            _LOGGER.warning(
                "Bridge %s: %d of %d WLED devices unreachable: %s",
                self.name,
                len(unreachable),
                len(self.devices),
                "; ".join(
                    f"{device['name']}: {unreachable[device['id']]}"
                    for device in self.devices
                    if device["id"] in unreachable
                ),
            )

        if data and self.saved_snapshots:
            off_ids = [
                device_id
                for device_id, state in data.items()
                if state.get("lor") != LIVE_OVERRIDE_OFF
            ]
            if off_ids:
                _LOGGER.info(
                    "Bridge %s: %d synced device(s) report lor!=0 "
                    "(possibly changed outside Home Assistant)",
                    self.name,
                    len(off_ids),
                )

        if data:
            self.data = data
        # Reconcile Hyperion even while WLED is unreachable, so a source
        # that failed to power on (or a stray source) is corrected without
        # waiting for the WLED API to recover.
        await self._async_poll_sources()
        await self._async_enforce_active_source()

        if not data:
            raise UpdateFailed("; ".join(unreachable.values()) or "no WLED data")

        return data

    async def _async_poll_sources(self) -> None:
        """Refresh all configured source states in parallel."""

        async def _poll(source_id: str, client: HyperionClient) -> None:
            try:
                led = await client.async_read_led_state(
                    self._source_targets(source_id)
                )
            except HyperionAPIError as err:
                self.source_states[source_id] = {
                    "configured": True,
                    "reachable": False,
                    "led": {},
                    "error": str(err),
                }
                if source_id == self.active_source:
                    _LOGGER.warning(
                        "Bridge %s: active source %s unreachable: %s",
                        self.name,
                        self._source_name(source_id),
                        err,
                    )
                else:
                    _LOGGER.debug(
                        "Bridge %s: source %s unreachable: %s",
                        self.name,
                        self._source_name(source_id),
                        err,
                    )
                return
            self.source_states[source_id] = {
                "configured": True,
                "reachable": True,
                "led": led,
            }

        await asyncio.gather(
            *(
                _poll(source_id, client)
                for source_id, client in self.source_clients.items()
                if client is not None
            )
        )

    async def _async_apply_source(self, source_id: str, enabled: bool) -> bool:
        """Ensure one source matches the desired LEDDEVICE state."""
        client = self.source_clients.get(source_id)
        if client is None:
            return True
        state = self.source_states.get(source_id, {})
        if state.get("reachable") is not True:
            return False
        led = state.get("led")
        if not isinstance(led, dict) or not led:
            return False
        if enabled and all(led.values()):
            return True
        if not enabled and not any(led.values()):
            return True
        try:
            if enabled:
                states, changed = await client.async_ensure_led_enabled(
                    self._source_targets(source_id)
                )
            else:
                states, changed = await client.async_ensure_led_disabled(
                    self._source_targets(source_id)
                )
        except HyperionAPIError as err:
            self.source_states[source_id] = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            if source_id == self.active_source:
                _LOGGER.warning(
                    "Bridge %s: could not set source %s: %s",
                    self.name,
                    self._source_name(source_id),
                    err,
                )
            else:
                _LOGGER.debug(
                    "Bridge %s: could not set source %s: %s",
                    self.name,
                    self._source_name(source_id),
                    err,
                )
            return False
        self.source_states[source_id] = {
            "configured": True,
            "reachable": True,
            "led": states,
        }
        if changed:
            _LOGGER.info(
                "Bridge %s: %s source %s on instances %s",
                self.name,
                "enabled" if enabled else "disabled",
                self._source_name(source_id),
                changed,
            )
        return True

    async def _async_enforce_active_source(self) -> None:
        """Reconcile every source and the WLED realtime gate."""
        if self.active_source not in self.sources and self.active_source != SOURCE_FREE:
            self.active_source = SOURCE_FREE
        await asyncio.gather(
            *(
                self._async_apply_source(source_id, False)
                for source_id in self.sources
                if source_id != self.active_source
            )
        )
        if self.active_source != SOURCE_FREE:
            await self._async_apply_source(self.active_source, True)
            if self._source_is_ready(self.active_source):
                await self._async_ensure_wled_on()

        if self.active_source == SOURCE_FREE:
            if self.source_error is not None:
                await self._async_ensure_lor(LIVE_OVERRIDE_UNTIL_REBOOT)
                return
            if all(not self._source_is_on(source_id) for source_id in self.sources):
                await self._async_ensure_lor(
                    LIVE_OVERRIDE_UNTIL_REBOOT if self.free_lock else LIVE_OVERRIDE_OFF
                )
            else:
                await self._async_ensure_lor(LIVE_OVERRIDE_UNTIL_REBOOT)
            return

        if self._source_is_ready(self.active_source) and all(
            not self._source_is_on(source_id)
            for source_id in self.sources
            if source_id != self.active_source
        ):
            await self._async_ensure_lor(LIVE_OVERRIDE_OFF)

    async def _async_ensure_lor(self, value: int) -> None:
        """Set the WLED realtime gate when it differs."""
        if not self._wled_reachable:
            return
        if self.data and not any(
            state.get("lor", LIVE_OVERRIDE_OFF) != value for state in self.data.values()
        ):
            return
        errors = await self._async_post_all({"lor": value}, raise_on_error=False)
        if errors:
            _LOGGER.debug(
                "Bridge %s: could not set lor=%s: %s",
                self.name,
                value,
                "; ".join(errors),
            )
        else:
            _LOGGER.info("Bridge %s: set lor=%s", self.name, value)

    async def _async_ensure_wled_on(self) -> None:
        """Turn WLED on when a realtime source is active."""
        if not self._wled_reachable:
            return
        if self.data and not any(
            state.get("on") is False for state in self.data.values()
        ):
            return
        errors = await self._async_post_all({"on": True}, raise_on_error=False)
        if errors:
            _LOGGER.debug(
                "Bridge %s: could not turn WLED on: %s",
                self.name,
                "; ".join(errors),
            )
        else:
            _LOGGER.info("Bridge %s: turned WLED on", self.name)

    async def async_load_saved_snapshot(self) -> None:
        """Load persisted source selection and WLED snapshots."""
        stored = await self.store.async_load()
        if not stored:
            return

        snapshots = stored.get("snapshots")
        if isinstance(snapshots, dict):
            self.saved_snapshots = {
                str(target): snapshot
                for target, snapshot in snapshots.items()
                if isinstance(snapshot, dict)
            }
        else:
            snapshot = stored.get("snapshot")
            if isinstance(snapshot, dict) and self.devices:
                self.saved_snapshots = {self.devices[0]["id"]: snapshot}

        active = stored.get("active_source")
        if not isinstance(active, str):
            active = (
                self.primary_source_id if stored.get("sync_enabled") else SOURCE_FREE
            )
        elif active not in self.sources and active != SOURCE_FREE:
            active = SOURCE_FREE
        self.active_source = active
        if active == SOURCE_FREE:
            self.saved_snapshots = {}

    async def async_set_source(self, target: str) -> None:
        """Select Free or one configured realtime source."""
        async with self._sync_lock:
            if target not in self.sources and target != SOURCE_FREE:
                raise HomeAssistantError(f"Unknown realtime source: {target}")
            if target == self.active_source:
                if target == SOURCE_FREE:
                    return
                # Re-apply the selection so a stale coordinator state or a
                # Hyperion restart does not leave LEDDEVICE off.
                try:
                    await self._async_enable_for_transition(target)
                except HomeAssistantError as err:
                    self.source_error = str(err)
                    await self._async_save_store()
                    raise
                self.source_error = None
                await self._async_ensure_lor(LIVE_OVERRIDE_OFF)
                await self._async_save_store()
                self.async_update_listeners()
                return
            if target == SOURCE_FREE:
                await self._async_transition_free()
            else:
                await self._async_transition_source(target)

    async def _async_transition_source(self, target: str) -> None:
        """Switch from Free or another source to the target source."""
        previous = self.active_source
        if previous == SOURCE_FREE:
            await self._async_capture_snapshot()

        results = await asyncio.gather(
            *(
                self._async_disable_for_transition(source_id)
                for source_id in self.sources
                if source_id != target
            )
        )
        errors = [error for result in results for error in result]
        if errors:
            self.source_error = "; ".join(errors)
            await self._async_save_store()
            raise HomeAssistantError(self.source_error)

        try:
            await self._async_enable_for_transition(target)
        except HomeAssistantError as err:
            if previous != SOURCE_FREE:
                try:
                    await self._async_enable_for_transition(previous)
                except HomeAssistantError as rollback_err:
                    self.source_error = f"{err}; rollback: {rollback_err}"
                    await self._async_ensure_lor(LIVE_OVERRIDE_UNTIL_REBOOT)
                    await self._async_save_store()
                    raise HomeAssistantError(self.source_error) from err
            self.source_error = str(err)
            await self._async_save_store()
            raise

        self.active_source = target
        self.source_error = None
        await self._async_ensure_lor(LIVE_OVERRIDE_OFF)
        await self._async_save_store()
        self.async_update_listeners()

    async def _async_transition_free(self) -> None:
        """Disable every source, restore WLED and release it."""
        errors: list[str] = []
        for source_id in self.sources:
            errors.extend(await self._async_disable_for_transition(source_id))
        errors.extend(await self._async_restore_saved_state())

        if errors:
            await self._async_ensure_lor(LIVE_OVERRIDE_UNTIL_REBOOT)
            self.active_source = SOURCE_FREE
            self.source_error = "; ".join(errors)
            self.saved_snapshots = {}
            await self._async_save_store()
            self.async_update_listeners()
            return

        await self._async_ensure_lor(
            LIVE_OVERRIDE_UNTIL_REBOOT if self.free_lock else LIVE_OVERRIDE_OFF
        )
        self.active_source = SOURCE_FREE
        self.source_error = None
        self.saved_snapshots = {}
        await self._async_save_store()
        self.async_update_listeners()

    async def _async_capture_snapshot(self) -> None:
        """Capture WLED state before entering a source from Free."""
        states: list[dict[str, Any]] | None = None
        if self._wled_reachable:
            try:
                states = await self._async_read_all()
            except HomeAssistantError as err:
                _LOGGER.warning(
                    "Bridge %s: could not snapshot WLED state: %s",
                    self.name,
                    err,
                )
        if states is None:
            if self.data and all(
                device["id"] in self.data for device in self.devices
            ):
                states = [self.data[device["id"]] for device in self.devices]
            else:
                self.saved_snapshots = {}
                await self._async_save_store()
                return
        self.saved_snapshots = {
            device["id"]: build_restorable_snapshot(state)
            for device, state in zip(self.devices, states, strict=True)
        }
        await self._async_save_store()

    async def _async_disable_for_transition(self, source_id: str) -> list[str]:
        """Disable a source before enabling another; connection errors are safe."""
        client = self.source_clients.get(source_id)
        if client is None:
            return []
        try:
            states, changed = await client.async_ensure_led_disabled(
                self._source_targets(source_id)
            )
        except HyperionConnectionError as err:
            self.source_states[source_id] = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            _LOGGER.debug(
                "Bridge %s: source %s unreachable; assuming it is off",
                self.name,
                self._source_name(source_id),
            )
            return []
        except HyperionAPIError as err:
            self.source_states[source_id] = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            return [f"{self._source_name(source_id)}: {err}"]
        self.source_states[source_id] = {
            "configured": True,
            "reachable": True,
            "led": states,
        }
        if changed:
            _LOGGER.info(
                "Bridge %s: disabled source %s on instances %s",
                self.name,
                self._source_name(source_id),
                changed,
            )
        return []

    async def _async_enable_for_transition(self, source_id: str) -> None:
        """Enable a source and raise a user-facing error on failure."""
        client = self.source_clients.get(source_id)
        if client is None:
            return
        try:
            states, changed = await client.async_ensure_led_enabled(
                self._source_targets(source_id)
            )
        except HyperionAPIError as err:
            self.source_states[source_id] = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            raise HomeAssistantError(f"{self._source_name(source_id)}: {err}") from err
        self.source_states[source_id] = {
            "configured": True,
            "reachable": True,
            "led": states,
        }
        if changed:
            _LOGGER.info(
                "Bridge %s: enabled source %s on instances %s",
                self.name,
                self._source_name(source_id),
                changed,
            )
        await self._async_ensure_wled_on()

    async def _async_save_store(self) -> None:
        """Persist the selected source and saved WLED snapshots."""
        await self.store.async_save(
            {
                "active_source": self.active_source,
                "sync_enabled": self.sync_enabled,
                "snapshots": self.saved_snapshots,
            }
        )

    async def _async_restore_saved_state(self) -> list[str]:
        """Restore saved WLED snapshots and return grouped errors."""
        if not self._wled_reachable:
            _LOGGER.debug(
                "Bridge %s: WLED unreachable, skipping state restore",
                self.name,
            )
            return []
        restore_devices: list[dict[str, Any]] = []
        restore_clients: list[WLEDClient] = []
        restore_payloads: list[dict[str, Any]] = []
        for client, device in zip(self.clients, self.devices, strict=True):
            snapshot = self.saved_snapshots.get(device["id"])
            if snapshot is None:
                continue
            restore_devices.append(device)
            restore_clients.append(client)
            restore_payloads.append(snapshot)

        if not restore_payloads:
            return []
        return await self._async_post_many(
            restore_clients,
            restore_devices,
            restore_payloads,
            "restore state",
            raise_on_error=False,
        )

    async def _async_read_all(self) -> list[dict[str, Any]]:
        """Read state from every WLED member."""
        results = await asyncio.gather(
            *(client.async_get_state() for client in self.clients),
            return_exceptions=True,
        )
        states: list[dict[str, Any]] = []
        errors: list[str] = []

        for device, result in zip(self.devices, results, strict=True):
            if isinstance(result, Exception):
                errors.append(f"{device['name']}: {result}")
                continue
            states.append(result)

        if errors:
            raise HomeAssistantError(
                "Failed to read state for WLED bridge members: " + "; ".join(errors)
            )

        return states

    async def _async_post_all(
        self, payload: dict[str, Any], *, raise_on_error: bool = True
    ) -> list[str]:
        """Post one payload to every WLED member."""
        return await self._async_post_many(
            self.clients,
            self.devices,
            [payload for _client in self.clients],
            "update state",
            raise_on_error=raise_on_error,
        )

    async def _async_post_many(
        self,
        clients: list[WLEDClient],
        devices: list[dict[str, Any]],
        payloads: list[dict[str, Any]],
        action: str,
        *,
        raise_on_error: bool = True,
    ) -> list[str]:
        """Post payloads to selected clients and surface grouped errors."""
        results = await asyncio.gather(
            *(
                client.async_set_state(payload)
                for client, payload in zip(clients, payloads, strict=True)
            ),
            return_exceptions=True,
        )
        errors = [
            f"Failed to {action} for {device['name']}: {result}"
            for device, result in zip(devices, results, strict=True)
            if isinstance(result, Exception)
        ]
        if errors and raise_on_error:
            raise HomeAssistantError("; ".join(errors))
        return errors
