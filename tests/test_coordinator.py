"""Tests for the bridge source coordinator."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.wled_hyperion_bridge.api import WLEDConnectionError
from custom_components.wled_hyperion_bridge.const import SOURCE_FREE
from custom_components.wled_hyperion_bridge.coordinator import (
    WLEDHyperionBridgeCoordinator,
)
from custom_components.wled_hyperion_bridge.hyperion import (
    HyperionAuthError,
    HyperionConnectionError,
)


class FakeClient:
    """Minimal WLED client double."""

    def __init__(self, state: dict[str, Any] | Exception):
        self._state = state
        self.get_calls = 0
        self.posts: list[dict[str, Any]] = []
        self.fail_on_post = False
        self.fail_on_lor: int | None = None
        self.fail_on_restore = False

    async def async_get_state(self) -> dict[str, Any]:
        self.get_calls += 1
        if isinstance(self._state, Exception):
            raise self._state
        return dict(self._state)

    async def async_set_state(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.posts.append(dict(payload))
        if (
            self.fail_on_post
            or (self.fail_on_lor is not None and payload.get("lor") == self.fail_on_lor)
            or (self.fail_on_restore and "bri" in payload)
        ):
            raise WLEDConnectionError("boom")
        if isinstance(self._state, dict):
            self._state = {**self._state, **payload}
        return {"success": True}


class FakeStore:
    """In-memory Store double."""

    def __init__(self, initial: Any = None):
        self.data = initial

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data

    async def async_remove(self):
        self.data = None


class FakeHyperion:
    """Minimal Hyperion client double."""

    def __init__(
        self, led: dict[int, bool] | None = None, error: Exception | None = None
    ):
        self.led = dict(led if led is not None else {0: True})
        self.error = error
        self.ensure_calls: list[list[int]] = []
        self.disable_calls: list[list[int]] = []
        self.read_calls: list[list[int]] = []

    async def async_read_led_state(self, instances: list[int]) -> dict[int, bool]:
        self.read_calls.append(list(instances))
        if self.error is not None:
            raise self.error
        targets = instances or sorted(self.led)
        return {idx: self.led.get(idx, False) for idx in targets}

    async def async_ensure_led_enabled(
        self, instances: list[int]
    ) -> tuple[dict[int, bool], list[int]]:
        self.ensure_calls.append(list(instances))
        if self.error is not None:
            raise self.error
        targets = instances or sorted(self.led)
        states = {idx: self.led.get(idx, False) for idx in targets}
        changed = [idx for idx in targets if not states[idx]]
        for idx in changed:
            self.led[idx] = True
            states[idx] = True
        return states, changed

    async def async_ensure_led_disabled(
        self, instances: list[int]
    ) -> tuple[dict[int, bool], list[int]]:
        self.disable_calls.append(list(instances))
        if self.error is not None:
            raise self.error
        targets = instances or sorted(self.led)
        states = {idx: self.led.get(idx, False) for idx in targets}
        changed = [idx for idx in targets if states[idx]]
        for idx in changed:
            self.led[idx] = False
            states[idx] = False
        return states, changed


def _devices() -> list[dict[str, Any]]:
    return [{"id": "a:80", "name": "A", "host": "a", "port": 80}]


def _source(source_id: str, name: str, host: str = "h") -> dict[str, Any]:
    return {
        "id": source_id,
        "name": name,
        "host": host,
        "port": 19444,
        "token": None,
        "all_instances": False,
        "instance": 0,
        "instances": [0],
    }


def _sources() -> list[dict[str, Any]]:
    return [_source("rpi", "RPi"), _source("pc", "PC", "pc")]


def _coordinator(
    clients,
    sources=None,
    source_clients=None,
    store=None,
    devices=None,
    free_lock=False,
):
    return WLEDHyperionBridgeCoordinator(
        hass=object(),
        clients=clients,
        devices=devices if devices is not None else _devices(),
        store=store if store is not None else FakeStore(),
        name="Test",
        update_interval=None,
        sources=_sources() if sources is None else sources,
        source_clients=source_clients or {},
        free_lock=free_lock,
    )


async def test_free_to_primary_saves_snapshot_and_enables() -> None:
    """Selecting a source from Free snapshots WLED and enables only it."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: False})
    pc = FakeHyperion(led={0: False})
    store = FakeStore()
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": pc},
        store=store,
    )

    await coord.async_set_source("rpi")

    assert coord.active_source == "rpi"
    assert coord.saved_snapshots["a:80"]["bri"] == 100
    assert rpi.led == {0: True}
    assert pc.led == {0: False}
    assert clients[0].posts[-1] == {"lor": 0}
    assert store.data["active_source"] == "rpi"
    assert store.data["sync_enabled"] is True


async def test_enter_source_turns_wled_on() -> None:
    """Entering a source powers WLED on even if it was off."""
    clients = [FakeClient({"on": False, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: False})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": FakeHyperion(led={0: False})},
    )

    await coord.async_set_source("rpi")

    assert clients[0]._state["on"] is True
    assert {"on": True} in clients[0].posts


async def test_enter_source_survives_wled_outage() -> None:
    """A WLED outage must not block selecting the Hyperion source."""
    clients = [FakeClient(WLEDConnectionError("down"))]
    rpi = FakeHyperion(led={0: False})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": FakeHyperion(led={0: False})},
    )

    await coord.async_set_source("rpi")

    assert coord.active_source == "rpi"
    assert rpi.led == {0: True}
    assert coord.saved_snapshots == {}
    assert coord.source_error is None


async def test_enter_source_skips_wled_when_known_unreachable() -> None:
    """A known WLED outage avoids the snapshot timeout and WLED posts."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: False})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": FakeHyperion(led={0: False})},
    )
    coord._wled_reachable = False

    await coord.async_set_source("rpi")

    assert coord.active_source == "rpi"
    assert rpi.led == {0: True}
    assert clients[0].get_calls == 0
    assert clients[0].posts == []


async def test_free_skips_restore_when_wled_unreachable() -> None:
    """Free stops the source even if WLED cannot be restored right now."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: True})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": FakeHyperion(led={0: False})},
        free_lock=False,
    )
    await coord.async_set_source("rpi")
    clients[0].posts.clear()
    coord._wled_reachable = False

    await coord.async_set_source(SOURCE_FREE)

    assert coord.active_source == SOURCE_FREE
    assert rpi.led == {0: False}
    assert clients[0].posts == []


async def test_source_switch_does_not_overwrite_snapshot() -> None:
    """Switching between sources keeps the Free-state snapshot."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: False})
    pc = FakeHyperion(led={0: False})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": pc},
    )
    await coord.async_set_source("rpi")
    clients[0]._state = {"on": True, "bri": 5, "lor": 0}
    snapshot = dict(coord.saved_snapshots["a:80"])

    await coord.async_set_source("pc")

    assert coord.active_source == "pc"
    assert coord.saved_snapshots["a:80"] == snapshot
    assert snapshot["bri"] == 100
    assert rpi.led == {0: False}
    assert pc.led == {0: True}


async def test_free_disables_all_and_restores_state() -> None:
    """Free disables sources, restores WLED and opens realtime."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: True})
    pc = FakeHyperion(led={0: False})
    store = FakeStore()
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": pc},
        store=store,
        free_lock=False,
    )
    await coord.async_set_source("rpi")
    clients[0]._state = {"on": True, "bri": 5, "lor": 0}

    await coord.async_set_source(SOURCE_FREE)

    assert coord.active_source == SOURCE_FREE
    assert coord.sync_enabled is False
    assert coord.saved_snapshots == {}
    assert rpi.led == {0: False}
    assert pc.led == {0: False}
    assert {"bri": 100, "on": True} in clients[0].posts
    assert clients[0]._state["bri"] == 100
    assert store.data["active_source"] == SOURCE_FREE


async def test_free_lock_uses_lor_two() -> None:
    """Free with lock enabled blocks realtime."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: True})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": FakeHyperion()},
        free_lock=True,
    )
    await coord.async_set_source("rpi")
    clients[0]._state = {"on": True, "bri": 100, "lor": 0}

    await coord.async_set_source(SOURCE_FREE)

    assert coord.active_source == SOURCE_FREE
    assert clients[0]._state["lor"] == 2
    assert clients[0].posts[-1] == {"lor": 2}


async def test_free_restore_failure_falls_back_to_lock() -> None:
    """A failed restore leaves WLED locked and reports the error."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: True})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": FakeHyperion()},
        free_lock=False,
    )
    await coord.async_set_source("rpi")
    clients[0]._state = {"on": True, "bri": 5, "lor": 0}
    clients[0].fail_on_restore = True

    await coord.async_set_source(SOURCE_FREE)

    assert coord.active_source == SOURCE_FREE
    assert coord.source_error is not None
    assert clients[0]._state["lor"] == 2
    assert rpi.led == {0: False}


async def test_source_enable_failure_rolls_back_previous() -> None:
    """A failing target source rollback re-enables the previous source."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: False})
    pc = FakeHyperion(led={0: False})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": pc},
    )
    await coord.async_set_source("rpi")
    pc.error = HyperionConnectionError("down")

    with pytest.raises(HomeAssistantError):
        await coord.async_set_source("pc")

    assert coord.active_source == "rpi"
    assert rpi.led == {0: True}
    assert coord.source_error is not None


async def test_source_disable_failure_aborts_transition() -> None:
    """A source that cannot be disabled blocks switching to another."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: True})
    pc = FakeHyperion(led={0: False})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": pc},
    )
    await coord.async_set_source("rpi")
    rpi.error = HyperionAuthError("denied")

    with pytest.raises(HomeAssistantError):
        await coord.async_set_source("pc")

    assert coord.active_source == "rpi"
    assert pc.led == {0: False}
    assert coord.source_error is not None
    assert "denied" in coord.source_error


async def test_poll_enforces_active_source() -> None:
    """Polling enables the active source and mutes the others."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: False})
    pc = FakeHyperion(led={0: True})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": pc},
    )
    coord.active_source = "rpi"

    await coord._async_update_data()

    assert rpi.led == {0: True}
    assert pc.led == {0: False}
    assert clients[0]._state["lor"] == 0


async def test_poll_reconciles_sources_when_wled_unreachable() -> None:
    """A WLED outage still repairs LEDDEVICE state on the sources."""
    clients = [FakeClient(WLEDConnectionError("down"))]
    rpi = FakeHyperion(led={0: False})
    pc = FakeHyperion(led={0: True})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": pc},
    )
    coord.active_source = "rpi"

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()

    assert rpi.led == {0: True}
    assert pc.led == {0: False}
    assert clients[0].posts == []


async def test_reselect_active_source_reenables_leddevice() -> None:
    """Reselecting the active source repairs a stale LEDDEVICE state."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 0})]
    rpi = FakeHyperion(led={0: False})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": FakeHyperion(led={0: False})},
    )
    coord.active_source = "rpi"

    await coord.async_set_source("rpi")

    assert coord.active_source == "rpi"
    assert rpi.ensure_calls == [[0]]
    assert rpi.led == {0: True}
    assert coord.source_error is None


async def test_poll_free_disables_all_sources() -> None:
    """Free mode mutes every source on poll."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    rpi = FakeHyperion(led={0: True})
    pc = FakeHyperion(led={0: True})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": pc},
        free_lock=False,
    )

    await coord._async_update_data()

    assert rpi.led == {0: False}
    assert pc.led == {0: False}
    assert clients[0]._state["lor"] == 0


async def test_poll_free_lock_keeps_lor_two() -> None:
    """Free with lock keeps WLED locked on poll."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 0})]
    rpi = FakeHyperion(led={0: True})
    coord = _coordinator(
        clients,
        source_clients={"rpi": rpi, "pc": FakeHyperion()},
        free_lock=True,
    )

    await coord._async_update_data()

    assert rpi.led == {0: False}
    assert clients[0]._state["lor"] == 2


async def test_load_store_legacy_sync_enabled_selects_primary() -> None:
    """A legacy ON store migrates to the primary source."""
    store = FakeStore(
        {
            "sync_enabled": True,
            "snapshots": {"a:80": {"on": True, "bri": 100}},
        }
    )
    coord = _coordinator([FakeClient({"lor": 0})], store=store)

    await coord.async_load_saved_snapshot()

    assert coord.active_source == "rpi"
    assert coord.saved_snapshots["a:80"]["bri"] == 100


async def test_load_store_active_source() -> None:
    """The persisted active source is restored."""
    store = FakeStore(
        {
            "active_source": "pc",
            "sync_enabled": False,
            "snapshots": {"a:80": {"on": True, "bri": 50}},
        }
    )
    coord = _coordinator([FakeClient({"lor": 0})], store=store)

    await coord.async_load_saved_snapshot()

    assert coord.active_source == "pc"
    assert coord.saved_snapshots["a:80"]["bri"] == 50


async def test_unknown_active_source_falls_back_to_free() -> None:
    """An active source removed from config falls back to Free."""
    store = FakeStore(
        {
            "active_source": "removed",
            "sync_enabled": True,
            "snapshots": {"a:80": {"on": True}},
        }
    )
    coord = _coordinator([FakeClient({"lor": 0})], store=store)

    await coord.async_load_saved_snapshot()

    assert coord.active_source == SOURCE_FREE
    assert coord.saved_snapshots == {}


async def test_unknown_source_is_rejected() -> None:
    """Unknown source ids cannot be selected."""
    coord = _coordinator([FakeClient({"lor": 0})])

    with pytest.raises(HomeAssistantError):
        await coord.async_set_source("missing")


async def test_wled_only_bridge_uses_implicit_source() -> None:
    """A bridge with no Hyperion keeps the legacy WLED gate."""
    clients = [FakeClient({"on": True, "bri": 100, "lor": 2})]
    store = FakeStore()
    coord = _coordinator(
        clients,
        sources=[],
        store=store,
        free_lock=True,
    )

    assert coord.active_source == SOURCE_FREE
    assert coord.primary_source_id == "wled"

    await coord.async_set_source("wled")
    assert coord.active_source == "wled"
    assert coord.saved_snapshots["a:80"]["bri"] == 100
    assert clients[0]._state["lor"] == 0

    await coord.async_set_source(SOURCE_FREE)
    assert coord.active_source == SOURCE_FREE
    assert coord.saved_snapshots == {}
    assert clients[0]._state["lor"] == 2
