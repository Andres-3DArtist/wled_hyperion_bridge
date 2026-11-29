"""Tests for the bridge switch attributes."""

from __future__ import annotations

from types import SimpleNamespace

from custom_components.wled_hyperion_bridge.const import OFF_BEHAVIOR_EXTERNAL
from custom_components.wled_hyperion_bridge.switch import HyperionSyncSwitch


class FakeEntry:
    """Minimal config entry double."""

    def __init__(self):
        self.data = {"name": "Test Bridge"}
        self.entry_id = "test-entry"
        self.title = "Test Bridge"


def test_switch_reports_off_behavior_and_external_error() -> None:
    """The switch exposes the release mode and the last external error."""
    coordinator = SimpleNamespace(
        devices=[],
        saved_snapshots={},
        unreachable={},
        hyperion_config=None,
        hyperion_state={"reachable": None, "led": {}},
        external_hyperion_config=None,
        external_hyperion_state={"reachable": None, "led": {}},
        sync_enabled=False,
        off_behavior=OFF_BEHAVIOR_EXTERNAL,
        external_error="Hyperion down",
    )

    switch = HyperionSyncSwitch(object(), coordinator, FakeEntry())  # type: ignore[arg-type]

    attributes = switch.extra_state_attributes
    assert attributes["mode"] == "external"
    assert attributes["off_behavior"] == OFF_BEHAVIOR_EXTERNAL
    assert attributes["external_error"] == "Hyperion down"
