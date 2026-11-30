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
    DEFAULT_OFF_BEHAVIOR,
    LIVE_OVERRIDE_OFF,
    LIVE_OVERRIDE_UNTIL_REBOOT,
    OFF_BEHAVIOR_EXTERNAL,
    OFF_BEHAVIOR_LOCK,
)
from .hyperion import HyperionAPIError, HyperionClient, HyperionConnectionError
from .snapshot import build_restorable_snapshot

_LOGGER = logging.getLogger(__name__)


class WLEDHyperionBridgeCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Coordinate WLED state and Hyperion sync control for one zone."""

    def __init__(
        self,
        hass: HomeAssistant,
        clients: list[WLEDClient],
        devices: list[dict[str, Any]],
        store: Store[dict[str, object]],
        name: str,
        update_interval,
        hyperion: HyperionClient | None = None,
        hyperion_config: dict[str, Any] | None = None,
        external_hyperion: HyperionClient | None = None,
        external_hyperion_config: dict[str, Any] | None = None,
        off_behavior: str = DEFAULT_OFF_BEHAVIOR,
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
        self.saved_snapshots: dict[str, dict[str, Any]] = {}
        self.sync_enabled = False
        self.off_behavior = (
            off_behavior
            if off_behavior in (OFF_BEHAVIOR_LOCK, OFF_BEHAVIOR_EXTERNAL)
            else DEFAULT_OFF_BEHAVIOR
        )
        self.external_error: str | None = None
        self.unreachable: dict[str, str] = {}
        self.hyperion = hyperion
        self.hyperion_config = hyperion_config
        self.hyperion_state: dict[str, Any] = {
            "configured": hyperion is not None,
            "reachable": None,
            "led": {},
        }
        self.external_hyperion = external_hyperion
        self.external_hyperion_config = external_hyperion_config
        self.external_hyperion_state: dict[str, Any] = {
            "configured": external_hyperion is not None,
            "reachable": None,
            "led": {},
        }
        self._sync_lock = asyncio.Lock()

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch current WLED state for all bridge members."""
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

        # Only fail the refresh when *all* members are down so one bad
        # device does not take the whole bridge offline.
        if not data:
            raise UpdateFailed("; ".join(unreachable.values()) or "no WLED data")

        # NOTE: sync state is owned by our snapshots, not by `lor`. A fresh
        # WLED reports lor=0 (realtime allowed), so deriving sync from `lor`
        # would show a never-enabled bridge as ON. Log divergence instead.
        if self.saved_snapshots:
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

        self.data = data
        await self._async_poll_hyperion()
        return data

    def _hyperion_targets(self) -> list[int]:
        """Return target Hyperion instances ([] means all)."""
        if self.hyperion is None or self.hyperion_config is None:
            return []
        return list(self.hyperion_config.get("instances", []))

    def _external_hyperion_targets(self) -> list[int]:
        """Return external Hyperion instances ([] means all)."""
        if self.external_hyperion is None or self.external_hyperion_config is None:
            return []
        return list(self.external_hyperion_config.get("instances", []))

    async def _async_poll_hyperion(self) -> None:
        """Refresh both Hyperion outputs and enforce the selected source."""
        await self._async_poll_managed_hyperion()
        await self._async_poll_external_hyperion()
        await self._async_enforce_source_arbitration()

    async def _async_poll_managed_hyperion(self) -> None:
        """Refresh the managed Hyperion LED output state."""
        if self.hyperion is None:
            return
        try:
            led = await self.hyperion.async_read_led_state(self._hyperion_targets())
        except HyperionAPIError as err:
            _LOGGER.warning("Bridge %s: Hyperion unreachable: %s", self.name, err)
            self.hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            return
        self.hyperion_state = {
            "configured": True,
            "reachable": True,
            "led": led,
        }

    async def _async_poll_external_hyperion(self) -> None:
        """Refresh the external Hyperion LED output state."""
        if self.external_hyperion is None:
            return
        try:
            led = await self.external_hyperion.async_read_led_state(
                self._external_hyperion_targets()
            )
        except HyperionAPIError as err:
            _LOGGER.debug(
                "Bridge %s: external Hyperion unreachable: %s", self.name, err
            )
            self.external_hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            return
        self.external_hyperion_state = {
            "configured": True,
            "reachable": True,
            "led": led,
        }

    async def _async_enforce_source_arbitration(self) -> None:
        """Reconcile both managed outputs and the WLED realtime gate."""
        if self.sync_enabled:
            managed_ok = await self._async_apply_managed_output(True)
            external_ok = await self._async_apply_external_output(False)
            if managed_ok and external_ok:
                await self._async_ensure_lor_zero()
            return

        if self.off_behavior != OFF_BEHAVIOR_EXTERNAL:
            return
        if self.external_error is not None:
            return
        managed_ok = await self._async_apply_managed_output(False)
        external_ok = await self._async_apply_external_output(True)
        if managed_ok and external_ok:
            await self._async_ensure_lor_zero()

    async def _async_apply_managed_output(self, enabled: bool) -> bool:
        """Ensure the managed Hyperion output matches the selected mode."""
        if self.hyperion is None:
            return True
        if self.hyperion_state.get("reachable") is not True:
            return False
        led = self.hyperion_state.get("led")
        if not isinstance(led, dict) or not led:
            return False
        if enabled and all(led.values()):
            return True
        if not enabled and not any(led.values()):
            return True
        try:
            if enabled:
                states, changed = await self.hyperion.async_ensure_led_enabled(
                    self._hyperion_targets()
                )
            else:
                states, changed = await self.hyperion.async_ensure_led_disabled(
                    self._hyperion_targets()
                )
        except HyperionAPIError as err:
            _LOGGER.debug(
                "Bridge %s: could not set managed Hyperion output: %s",
                self.name,
                err,
            )
            self.hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            return False
        self.hyperion_state = {
            "configured": True,
            "reachable": True,
            "led": states,
        }
        if changed:
            _LOGGER.info(
                "Bridge %s: %s managed Hyperion LED output on instances %s",
                self.name,
                "enabled" if enabled else "disabled",
                changed,
            )
        return True

    async def _async_apply_external_output(self, enabled: bool) -> bool:
        """Ensure the external Hyperion output matches the selected mode."""
        if self.external_hyperion is None:
            return True
        if self.external_hyperion_state.get("reachable") is not True:
            return True
        led = self.external_hyperion_state.get("led")
        if not isinstance(led, dict) or not led:
            return True
        if enabled and all(led.values()):
            return True
        if not enabled and not any(led.values()):
            return True
        try:
            if enabled:
                states, changed = await self.external_hyperion.async_ensure_led_enabled(
                    self._external_hyperion_targets()
                )
            else:
                states, changed = await self.external_hyperion.async_ensure_led_disabled(
                    self._external_hyperion_targets()
                )
        except HyperionAPIError as err:
            _LOGGER.debug(
                "Bridge %s: could not set external Hyperion output: %s",
                self.name,
                err,
            )
            self.external_hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            return False
        self.external_hyperion_state = {
            "configured": True,
            "reachable": True,
            "led": states,
        }
        if changed:
            _LOGGER.info(
                "Bridge %s: %s external Hyperion LED output on instances %s",
                self.name,
                "enabled" if enabled else "disabled",
                changed,
            )
        return True

    async def _async_ensure_lor_zero(self) -> None:
        """Reopen WLED realtime once the selected source is ready."""
        if not self.data:
            return
        if not any(
            state.get("lor", LIVE_OVERRIDE_OFF) != LIVE_OVERRIDE_OFF
            for state in self.data.values()
        ):
            return
        errors = await self._async_post_all(
            {"lor": LIVE_OVERRIDE_OFF}, raise_on_error=False
        )
        if errors:
            _LOGGER.debug(
                "Bridge %s: could not restore lor=0: %s",
                self.name,
                "; ".join(errors),
            )
        else:
            _LOGGER.info("Bridge %s: restored lor=0 for selected source", self.name)

    async def async_load_saved_snapshot(self) -> None:
        """Load persisted WLED state snapshots."""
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

        self.sync_enabled = bool(self.saved_snapshots)

    async def async_set_sync_enabled(self, enabled: bool) -> None:
        """Enable or disable Hyperion realtime sync handling."""
        async with self._sync_lock:
            if enabled:
                await self._async_enable_sync()
            else:
                await self._async_disable_sync()

        await self.async_request_refresh()

    async def _async_enable_sync(self) -> None:
        """Allow all WLED members to accept Hyperion DDP realtime data."""
        self.external_error = None
        await self._async_mute_external_hyperion()
        if self.sync_enabled and self.saved_snapshots:
            _LOGGER.debug("Bridge %s already in sync; ensuring lor=0", self.name)
            await self._async_post_all({"lor": LIVE_OVERRIDE_OFF})
            return
        states = await self._async_read_all()
        self.saved_snapshots = {
            device["id"]: build_restorable_snapshot(state)
            for device, state in zip(self.devices, states, strict=True)
        }
        await self._async_save_snapshot(sync_enabled=True)
        _LOGGER.debug(
            "Bridge %s: snapshots saved for %d devices, enabling sync",
            self.name,
            len(self.saved_snapshots),
        )
        await self._async_post_all({"lor": LIVE_OVERRIDE_OFF})
        # Optimistic flip: WLED already reacts to lor, so update the switch
        # now instead of making it wait for Hyperion + the final refresh.
        self.sync_enabled = True
        self.async_update_listeners()
        try:
            await self._async_ensure_hyperion_output()
        except HomeAssistantError:
            self.sync_enabled = False
            self.async_update_listeners()
            raise

    async def _async_mute_external_hyperion(self) -> None:
        """Disable the external Hyperion output before using the RPi."""
        if self.external_hyperion is None:
            return
        try:
            states, changed = await self.external_hyperion.async_ensure_led_disabled(
                self._external_hyperion_targets()
            )
        except HyperionConnectionError as err:
            self.external_hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            _LOGGER.info(
                "Bridge %s: external Hyperion unreachable; assuming it is off",
                self.name,
            )
            return
        except HyperionAPIError as err:
            self.external_hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            self.external_error = (
                f"External Hyperion output could not be disabled: {err}"
            )
            _LOGGER.warning("Bridge %s: %s", self.name, self.external_error)
            raise HomeAssistantError(self.external_error) from err
        self.external_hyperion_state = {
            "configured": True,
            "reachable": True,
            "led": states,
        }
        if changed:
            _LOGGER.debug(
                "Bridge %s: muted external Hyperion LED output on instances %s",
                self.name,
                changed,
            )

    async def _async_ensure_hyperion_output(self) -> None:
        """Enable Hyperion LEDDEVICE output on targets that have it off.

        Failures raise so the switch does not claim success while the LEDs
        stay dark.
        """
        if self.hyperion is None:
            return
        targets = self._hyperion_targets()
        try:
            states, changed = await self.hyperion.async_ensure_led_enabled(targets)
        except HyperionAPIError as err:
            self.hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            raise HomeAssistantError(f"Hyperion output could not be enabled: {err}") from err
        self.hyperion_state = {
            "configured": True,
            "reachable": True,
            "led": states,
        }
        if changed:
            _LOGGER.debug(
                "Bridge %s: enabled Hyperion LED output on instances %s",
                self.name,
                changed,
            )

    async def _async_disable_sync(self) -> None:
        """Disable sync using the configured behavior when off."""
        if self.off_behavior == OFF_BEHAVIOR_EXTERNAL:
            await self._async_disable_sync_external()
            return
        await self._async_disable_sync_locked()

    async def _async_disable_sync_locked(self) -> None:
        """Ignore realtime input and restore saved WLED state on all members."""
        _LOGGER.debug("Bridge %s: disabling sync (locked)", self.name)
        self.external_error = None
        errors = await self._async_post_all(
            {"lor": LIVE_OVERRIDE_UNTIL_REBOOT, "live": False},
            raise_on_error=False,
        )
        errors.extend(await self._async_restore_saved_state())

        if errors:
            await self._async_save_snapshot(sync_enabled=True)
            raise HomeAssistantError("; ".join(errors))

        self.sync_enabled = False
        self.saved_snapshots = {}
        await self.store.async_remove()
        # Optimistic flip: WLED already restored, update the switch now
        # instead of making it wait for the final refresh.
        self.async_update_listeners()

    async def _async_disable_sync_external(self) -> None:
        """Release WLED for an external realtime source.

        WLED is blocked first so no source can stream while Hyperion is being
        disabled. If Hyperion cannot be disabled, WLED stays locked and the
        error is exposed instead of leaving two sources fighting.
        """
        _LOGGER.debug("Bridge %s: disabling sync (external source)", self.name)
        self.external_error = None
        errors = await self._async_post_all(
            {"lor": LIVE_OVERRIDE_UNTIL_REBOOT, "live": False},
            raise_on_error=False,
        )
        if errors:
            errors.extend(await self._async_restore_saved_state())
            await self._async_save_snapshot(sync_enabled=True)
            raise HomeAssistantError("; ".join(errors))

        hyperion_error: str | None = None
        if self.hyperion is not None:
            try:
                states, changed = await self.hyperion.async_ensure_led_disabled(
                    self._hyperion_targets()
                )
            except HyperionAPIError as err:
                hyperion_error = str(err)
                self.hyperion_state = {
                    "configured": True,
                    "reachable": False,
                    "led": {},
                    "error": hyperion_error,
                }
                _LOGGER.warning(
                    "Bridge %s: could not disable Hyperion output: %s",
                    self.name,
                    err,
                )
            else:
                self.hyperion_state = {
                    "configured": True,
                    "reachable": True,
                    "led": states,
                }
                if changed:
                    _LOGGER.debug(
                        "Bridge %s: disabled Hyperion LED output on instances %s",
                        self.name,
                        changed,
                    )

        restore_errors = await self._async_restore_saved_state()
        if restore_errors:
            errors = list(restore_errors)
            if hyperion_error is not None:
                errors.append(
                    f"Hyperion output could not be disabled: {hyperion_error}"
                )
            if self.hyperion is not None:
                try:
                    states, _changed = await self.hyperion.async_ensure_led_enabled(
                        self._hyperion_targets()
                    )
                except HyperionAPIError as err:
                    errors.append(f"Hyperion output could not be re-enabled: {err}")
                else:
                    self.hyperion_state = {
                        "configured": True,
                        "reachable": True,
                        "led": states,
                    }
            # Stay ON: reopen realtime so the managed source can resume.
            errors.extend(
                await self._async_post_all(
                    {"lor": LIVE_OVERRIDE_OFF}, raise_on_error=False
                )
            )
            self.external_error = "; ".join(errors)
            await self._async_save_snapshot(sync_enabled=True)
            raise HomeAssistantError("; ".join(errors))

        if hyperion_error is not None:
            self.external_error = hyperion_error
        else:
            external_error = await self._async_enable_external_hyperion()
            if external_error is not None:
                self.external_error = external_error
            else:
                release_errors = await self._async_post_all(
                    {"lor": LIVE_OVERRIDE_OFF}, raise_on_error=False
                )
                if release_errors:
                    self.external_error = "; ".join(release_errors)
                    _LOGGER.warning(
                        "Bridge %s: could not release WLED for external realtime: %s",
                        self.name,
                        self.external_error,
                    )
                    await self._async_post_all(
                        {"lor": LIVE_OVERRIDE_UNTIL_REBOOT, "live": False},
                        raise_on_error=False,
                    )
                else:
                    _LOGGER.debug(
                        "Bridge %s: released WLED for external realtime", self.name
                    )

        self.sync_enabled = False
        self.saved_snapshots = {}
        await self.store.async_remove()
        self.async_update_listeners()

    async def _async_enable_external_hyperion(self) -> str | None:
        """Enable the external output; return an error when it is reachable."""
        if self.external_hyperion is None:
            return None
        try:
            states, changed = await self.external_hyperion.async_ensure_led_enabled(
                self._external_hyperion_targets()
            )
        except HyperionConnectionError as err:
            self.external_hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            _LOGGER.info(
                "Bridge %s: external Hyperion unreachable; WLED released for later",
                self.name,
            )
            return None
        except HyperionAPIError as err:
            self.external_hyperion_state = {
                "configured": True,
                "reachable": False,
                "led": {},
                "error": str(err),
            }
            message = f"External Hyperion output could not be enabled: {err}"
            _LOGGER.warning("Bridge %s: %s", self.name, message)
            return message
        self.external_hyperion_state = {
            "configured": True,
            "reachable": True,
            "led": states,
        }
        if changed:
            _LOGGER.debug(
                "Bridge %s: enabled external Hyperion LED output on instances %s",
                self.name,
                changed,
            )
        return None

    async def _async_restore_saved_state(self) -> list[str]:
        """Restore saved WLED snapshots and return grouped errors."""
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

    async def _async_save_snapshot(self, sync_enabled: bool) -> None:
        """Persist the current saved snapshots."""
        await self.store.async_save(
            {
                "sync_enabled": sync_enabled,
                "snapshots": self.saved_snapshots,
            }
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
                "Failed to read state for WLED bridge members: "
                + "; ".join(errors)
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
