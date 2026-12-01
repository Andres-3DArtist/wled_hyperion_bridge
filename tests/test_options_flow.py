"""Regression tests for the options flow HA compatibility.

On HA 2025.12+, OptionsFlow.config_entry is a read-only property that HA
injects. Passing the entry to the constructor (or assigning
self.config_entry) raises AttributeError and the Configure dialog fails
with 500. These tests lock in the supported construction contract.
"""

from __future__ import annotations

import pytest

from custom_components.wled_hyperion_bridge.config_flow import (
    WLEDHyperionBridgeConfigFlow,
    WLEDHyperionBridgeOptionsFlow,
    _update_bridge_external_hyperion_and_schedule_reload,
    _update_bridge_off_behavior_and_schedule_reload,
    _update_bridge_sources_and_schedule_reload,
)
from custom_components.wled_hyperion_bridge.const import (
    CONF_EXTERNAL_HYPERION,
    CONF_FREE_LOCK,
    CONF_OFF_BEHAVIOR,
    CONF_SOURCES,
    DEFAULT_OFF_BEHAVIOR,
    OFF_BEHAVIOR_EXTERNAL,
)


class FakeEntry:
    """Minimal config entry double."""

    def __init__(self):
        self.data: dict = {}
        self.options: dict = {}
        self.entry_id = "test-entry"
        self.title = "Test Bridge"


class FakeConfigEntries:
    """Capture config-entry updates and reload tasks."""

    def __init__(self):
        self.updated_data: dict | None = None

    def async_update_entry(self, entry, data):
        self.updated_data = data

    async def async_reload(self, entry_id):
        return True


class FakeHass:
    """Minimal Home Assistant double for options helpers."""

    def __init__(self):
        self.config_entries = FakeConfigEntries()
        self.tasks: list = []

    def async_create_task(self, coro):
        self.tasks.append(coro)
        coro.close()


def test_options_flow_defines_no_custom_init() -> None:
    """The flow must rely on HA's injected config_entry property."""
    assert "__init__" not in WLEDHyperionBridgeOptionsFlow.__dict__


def test_options_flow_constructs_without_arguments() -> None:
    """Direct construction takes no entry (as HA instantiates it)."""
    flow = WLEDHyperionBridgeOptionsFlow()

    with pytest.raises(ValueError):
        _ = flow.config_entry


def test_async_get_options_flow_ignores_entry_argument() -> None:
    """The factory must not forward the entry to the constructor."""
    flow = WLEDHyperionBridgeConfigFlow.async_get_options_flow(FakeEntry())  # type: ignore[arg-type]

    assert isinstance(flow, WLEDHyperionBridgeOptionsFlow)


def test_injected_config_entry_is_exposed() -> None:
    """Once HA injects the entry, steps can read it via the property."""
    entry = FakeEntry()
    flow = WLEDHyperionBridgeOptionsFlow()
    flow._config_entry = entry  # what the HA flow manager does internally

    assert flow.config_entry is entry


def test_off_behavior_external_is_persisted() -> None:
    """Selecting external mode stores the option and reloads the entry."""
    entry = FakeEntry()
    entry.data = {"name": "Test Bridge"}
    hass = FakeHass()

    _update_bridge_off_behavior_and_schedule_reload(hass, entry, OFF_BEHAVIOR_EXTERNAL)

    assert hass.config_entries.updated_data is not None
    assert hass.config_entries.updated_data[CONF_OFF_BEHAVIOR] == OFF_BEHAVIOR_EXTERNAL
    assert len(hass.tasks) == 1


def test_off_behavior_default_is_removed() -> None:
    """The default lock mode is represented by the absence of the key."""
    entry = FakeEntry()
    entry.data = {CONF_OFF_BEHAVIOR: OFF_BEHAVIOR_EXTERNAL}
    hass = FakeHass()

    _update_bridge_off_behavior_and_schedule_reload(hass, entry, DEFAULT_OFF_BEHAVIOR)

    assert hass.config_entries.updated_data is not None
    assert CONF_OFF_BEHAVIOR not in hass.config_entries.updated_data


def test_off_behavior_invalid_value_falls_back_to_default() -> None:
    """An unexpected value cannot enable external mode."""
    entry = FakeEntry()
    entry.data = {CONF_OFF_BEHAVIOR: OFF_BEHAVIOR_EXTERNAL}
    hass = FakeHass()

    _update_bridge_off_behavior_and_schedule_reload(hass, entry, "bogus")

    assert hass.config_entries.updated_data is not None
    assert CONF_OFF_BEHAVIOR not in hass.config_entries.updated_data


async def test_options_flow_add_source_step() -> None:
    """The menu opens the add-source form."""
    entry = FakeEntry()
    entry.data = {}
    flow = WLEDHyperionBridgeOptionsFlow()
    flow._config_entry = entry
    flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}

    form = await flow.async_step_init({"action": "add_source"})

    assert form["type"] == "form"
    assert form["step_id"] == "add_source"


async def test_options_flow_free_mode_step_and_persist() -> None:
    """Free mode settings can be opened and persisted."""
    entry = FakeEntry()
    entry.data = {}
    hass = FakeHass()
    flow = WLEDHyperionBridgeOptionsFlow()
    flow._config_entry = entry
    flow.hass = hass
    flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
    flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}

    form = await flow.async_step_init({"action": "free_mode"})
    assert form["type"] == "form"
    assert form["step_id"] == "free_mode"

    result = await flow.async_step_free_mode({CONF_FREE_LOCK: True})
    assert result["type"] == "create_entry"
    assert hass.config_entries.updated_data is not None
    assert hass.config_entries.updated_data[CONF_FREE_LOCK] is True


def test_sources_are_persisted_and_removed() -> None:
    """Sources are written to entry data and legacy fields are removed."""
    entry = FakeEntry()
    entry.data = {"hyperion": {"host": "old"}}
    hass = FakeHass()
    source = {
        "id": "rpi",
        "name": "RPi",
        "host": "192.168.1.204",
        "port": 19444,
        "token": None,
        "all_instances": False,
        "instance": 0,
        "instances": [0],
    }

    _update_bridge_sources_and_schedule_reload(hass, entry, [source])

    assert hass.config_entries.updated_data is not None
    assert hass.config_entries.updated_data[CONF_SOURCES] == [source]
    assert "hyperion" not in hass.config_entries.updated_data
    assert CONF_FREE_LOCK in hass.config_entries.updated_data
    assert len(hass.tasks) == 1

    entry.data = hass.config_entries.updated_data
    _update_bridge_sources_and_schedule_reload(hass, entry, [])

    assert hass.config_entries.updated_data is not None
    assert hass.config_entries.updated_data[CONF_SOURCES] == []


def test_external_hyperion_is_persisted_and_removed() -> None:
    """The external endpoint can be saved and removed."""
    entry = FakeEntry()
    entry.data = {}
    hass = FakeHass()
    config = {
        "host": "192.168.1.50",
        "port": 19444,
        "token": None,
        "all_instances": False,
        "instance": 0,
        "instances": [0],
    }

    _update_bridge_external_hyperion_and_schedule_reload(hass, entry, config)

    assert hass.config_entries.updated_data is not None
    assert hass.config_entries.updated_data[CONF_EXTERNAL_HYPERION] == config
    assert len(hass.tasks) == 1

    entry.data = hass.config_entries.updated_data
    _update_bridge_external_hyperion_and_schedule_reload(hass, entry, None)

    assert hass.config_entries.updated_data is not None
    assert CONF_EXTERNAL_HYPERION not in hass.config_entries.updated_data
