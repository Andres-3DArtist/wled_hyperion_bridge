"""Select platform for WLED Hyperion Bridge."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_AREA_ID, DEFAULT_NAME, DOMAIN, SOURCE_FREE
from .coordinator import WLEDHyperionBridgeCoordinator

FREE_OPTION = "Free"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the bridge source selector."""
    coordinator: WLEDHyperionBridgeCoordinator = entry.runtime_data
    async_add_entities([HyperionSourceSelect(hass, coordinator, entry)])


class HyperionSourceSelect(
    CoordinatorEntity[WLEDHyperionBridgeCoordinator], SelectEntity
):
    """Select the active realtime source or Free."""

    _attr_has_entity_name = True
    _attr_translation_key = "source"
    _attr_icon = "mdi:source-branch"

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: WLEDHyperionBridgeCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the source selector."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_source"
        self._attr_name = "Source"
        device_info: DeviceInfo = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": entry.data.get(CONF_NAME, DEFAULT_NAME),
            "manufacturer": "WLED",
            "model": "WLED DDP realtime bridge",
        }
        area_name = self._area_name(hass)
        if area_name:
            device_info["suggested_area"] = area_name
        self._attr_device_info = device_info

    def _area_name(self, hass: HomeAssistant) -> str | None:
        """Return the configured Home Assistant area name."""
        area_id = self._entry.data.get(CONF_AREA_ID)
        if not area_id:
            return None
        area = ar.async_get(hass).async_get_area(area_id)
        return area.name if area else None

    @property
    def options(self) -> list[str]:
        """Return Free plus every configured source name."""
        return [FREE_OPTION] + [
            str(self.coordinator.sources[source_id].get("name", source_id))
            for source_id in self.coordinator.source_order
        ]

    @property
    def current_option(self) -> str:
        """Return the active source name or Free."""
        active = self.coordinator.active_source
        if active == SOURCE_FREE:
            return FREE_OPTION
        source = self.coordinator.sources.get(active)
        return str(source.get("name", active)) if source else FREE_OPTION

    @property
    def available(self) -> bool:
        """Keep the selector usable while the WLED poll is failing.

        A transient WLED outage must not block a source change: the
        coordinator retries the WLED gate once the device is back.
        """
        return True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return source state details."""
        return {
            "active_source": self.coordinator.active_source,
            "free_lock": self.coordinator.free_lock,
            "source_error": self.coordinator.source_error,
            "snapshot_saved": bool(self.coordinator.saved_snapshots),
            "unreachable": [
                {
                    "id": device_id,
                    "error": self.coordinator.unreachable.get(device_id, ""),
                }
                for device_id in self.coordinator.unreachable
            ],
            "sources": {
                source_id: {
                    "name": self.coordinator.sources[source_id].get("name"),
                    "host": self.coordinator.sources[source_id].get("host"),
                    "reachable": self.coordinator.source_states.get(source_id, {}).get(
                        "reachable"
                    ),
                    "led_enabled": self.coordinator.source_states.get(
                        source_id, {}
                    ).get("led"),
                    "error": self.coordinator.source_states.get(source_id, {}).get(
                        "error"
                    ),
                }
                for source_id in self.coordinator.source_order
            },
        }

    async def async_select_option(self, option: str) -> None:
        """Select Free or a configured source by name."""
        if option == FREE_OPTION:
            await self.coordinator.async_set_source(SOURCE_FREE)
            return
        for source_id in self.coordinator.source_order:
            if (
                str(self.coordinator.sources[source_id].get("name", source_id))
                == option
            ):
                await self.coordinator.async_set_source(source_id)
                return
        raise HomeAssistantError(f"Unknown source option: {option}")
