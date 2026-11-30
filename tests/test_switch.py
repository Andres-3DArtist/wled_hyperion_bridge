"""Tests for the bridge switch attributes."""

from __future__ import annotations

from types import SimpleNamespace

from custom_components.wled_hyperion_bridge.switch import HyperionSyncSwitch


class FakeEntry:
    """Minimal config entry double."""

    def __init__(self):
        self.data = {"name": "Test Bridge"}
        self.entry_id = "test-entry"
        self.title = "Test Bridge"


def test_switch_reports_active_source_and_source_state() -> None:
    """The legacy switch exposes the active source and source details."""
    sources = {
        "rpi": {
            "id": "rpi",
            "name": "RPi",
            "host": "192.168.1.204",
            "port": 19444,
            "instances": [0],
        }
    }
    coordinator = SimpleNamespace(
        devices=[],
        saved_snapshots={},
        unreachable={},
        source_order=["rpi"],
        sources=sources,
        source_states={"rpi": {"reachable": True, "led": {0: True}, "error": None}},
        primary_source_id="rpi",
        secondary_source_id=None,
        active_source="rpi",
        free_lock=False,
        source_error=None,
        external_error=None,
        sync_enabled=True,
    )

    switch = HyperionSyncSwitch(object(), coordinator, FakeEntry())  # type: ignore[arg-type]

    attributes = switch.extra_state_attributes
    assert switch.is_on is True
    assert attributes["mode"] == "rpi"
    assert attributes["active_source"] == "rpi"
    assert attributes["sources"]["rpi"]["name"] == "RPi"
    assert attributes["hyperion"]["name"] == "RPi"
    assert attributes["external_hyperion"] is None
    assert attributes["source_error"] is None
