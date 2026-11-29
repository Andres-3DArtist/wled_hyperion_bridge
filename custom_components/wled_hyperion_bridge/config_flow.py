"""Config flow for WLED Hyperion Bridge."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import WLEDAPIError, WLEDClient
from .const import (
    CONF_ACTION,
    CONF_AREA_ID,
    CONF_BRIDGE_NAME,
    CONF_DEVICE_NAME,
    CONF_DEVICES,
    CONF_EXTERNAL_HYPERION,
    CONF_HOST,
    CONF_HYPERION,
    CONF_HYPERION_ALL_INSTANCES,
    CONF_HYPERION_HOST,
    CONF_HYPERION_INSTANCE,
    CONF_HYPERION_PORT,
    CONF_HYPERION_TOKEN,
    CONF_OFF_BEHAVIOR,
    CONF_PORT,
    CONF_REMOVE_IDS,
    DEFAULT_HYPERION_INSTANCE,
    DEFAULT_HYPERION_PORT,
    DEFAULT_NAME,
    DEFAULT_OFF_BEHAVIOR,
    DEFAULT_PORT,
    DOMAIN,
    MAX_HYPERION_INSTANCE,
    OFF_BEHAVIOR_EXTERNAL,
    OFF_BEHAVIOR_LOCK,
)
from .devices import (
    devices_from_entry,
    merge_device,
    normalize_device,
    remove_devices,
    validate_host,
    validate_port,
)
from .hyperion import (
    HyperionAPIError,
    HyperionAuthError,
    HyperionClient,
    HyperionConnectionError,
    HyperionInstanceError,
    normalize_hyperion_config,
)

_LOGGER = logging.getLogger(__name__)


def _field_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """Validate host/port locally before hitting the network."""
    errors: dict[str, str] = {}
    try:
        validate_host(user_input.get(CONF_HOST))
    except ValueError:
        errors[CONF_HOST] = "invalid_host"
    try:
        validate_port(user_input.get(CONF_PORT, DEFAULT_PORT))
    except ValueError:
        errors[CONF_PORT] = "invalid_port"
    name = user_input.get(CONF_DEVICE_NAME)
    if name is not None and len(str(name).strip()) > 255:
        errors[CONF_DEVICE_NAME] = "invalid_device_name"
    return errors


async def validate_device(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate one WLED device and return normalized device data."""
    device = normalize_device(data)
    client = WLEDClient(
        session=async_get_clientsession(hass),
        host=device[CONF_HOST],
        port=device[CONF_PORT],
    )
    await client.async_get_state()
    return device


def _device_schema() -> vol.Schema:
    """Return the WLED member form schema."""
    return vol.Schema(
        {
            vol.Required(CONF_HOST): str,
            vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
            vol.Optional(CONF_DEVICE_NAME): str,
        }
    )


def _bridge_schema() -> vol.Schema:
    """Return the bridge creation form schema."""
    return vol.Schema(
        {
            vol.Required(CONF_BRIDGE_NAME, default=DEFAULT_NAME): str,
            vol.Required(CONF_AREA_ID): selector.AreaSelector(),
        }
    )


def _hyperion_schema(current: dict[str, Any] | None = None) -> vol.Schema:
    """Return the optional Hyperion output control form schema."""
    current = current or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_HYPERION_HOST, default=str(current.get(CONF_HYPERION_HOST) or "")
            ): str,
            vol.Optional(
                CONF_HYPERION_PORT,
                default=int(current.get(CONF_HYPERION_PORT, DEFAULT_HYPERION_PORT)),
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Optional(
                CONF_HYPERION_TOKEN, default=str(current.get(CONF_HYPERION_TOKEN) or "")
            ): str,
            vol.Optional(
                CONF_HYPERION_ALL_INSTANCES,
                default=bool(current.get(CONF_HYPERION_ALL_INSTANCES, False)),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_HYPERION_INSTANCE,
                default=int(
                    current.get(CONF_HYPERION_INSTANCE, DEFAULT_HYPERION_INSTANCE)
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=MAX_HYPERION_INSTANCE, mode="box"
                )
            ),
        }
    )


def _behavior_schema(current: str) -> vol.Schema:
    """Return the realtime access form schema."""
    return vol.Schema(
        {
            vol.Required(CONF_OFF_BEHAVIOR, default=current): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value=OFF_BEHAVIOR_LOCK,
                            label="Lock WLED (ignore external realtime)",
                        ),
                        selector.SelectOptionDict(
                            value=OFF_BEHAVIOR_EXTERNAL,
                            label="Allow external realtime (disable Hyperion output)",
                        ),
                    ]
                )
            )
        }
    )


async def validate_hyperion(
    hass: HomeAssistant,
    data: dict[str, Any],
    *,
    request_timeout: float = 10.0,
) -> dict[str, Any] | None:
    """Validate optional Hyperion config with a live read-only probe.

    Returns the normalized config, or None when no host was given (the
    bridge stays WLED-only). Probing never writes to Hyperion.
    """
    config = normalize_hyperion_config(data)
    if config is None:
        return None
    client = HyperionClient(
        host=config[CONF_HYPERION_HOST],
        port=config[CONF_HYPERION_PORT],
        token=config[CONF_HYPERION_TOKEN],
        request_timeout=request_timeout,
    )
    await client.async_read_led_state(config["instances"])
    return config


def _bridge_unique_id(area_id: str | None, bridge_name: str) -> str:
    """Return a normalized unique id for a bridge."""
    normalized_name = " ".join(bridge_name.strip().lower().split())
    return f"bridge:{area_id}:{normalized_name}"


class WLEDHyperionBridgeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for WLED Hyperion Bridge."""

    VERSION = 3

    def __init__(self) -> None:
        """Initialize flow state."""
        self._bridge_name = DEFAULT_NAME
        self._area_id: str | None = None
        self._devices: list[dict[str, Any]] = []
        self._hyperion: dict[str, Any] | None = None
        self._target_entry: config_entries.ConfigEntry | None = None

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return WLEDHyperionBridgeOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Route setup to bridge creation or existing bridge membership."""
        entries = self._async_current_entries()
        if entries:
            return await self.async_step_action()
        return await self.async_step_bridge(user_input)

    async def async_step_action(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose whether to create a bridge or add a WLED to an existing one."""
        entries = self._async_current_entries()
        if user_input is not None:
            action = str(user_input["action"])
            if action == "create_bridge":
                return await self.async_step_bridge()

            entry_id = action.removeprefix("add_device:")
            self._target_entry = next(
                (entry for entry in entries if entry.entry_id == entry_id), None
            )
            if self._target_entry is None:
                _LOGGER.warning("Selected bridge %s no longer exists", entry_id)
                return await self.async_step_action()
            if CONF_AREA_ID not in self._target_entry.data:
                return await self.async_step_assign_area()
            return await self.async_step_existing_device()

        action_options = {"create_bridge": "Create new bridge"}
        action_options.update(
            {
                f"add_device:{entry.entry_id}": f"Add WLED to {entry.title}"
                for entry in entries
            }
        )
        return self.async_show_form(
            step_id="action",
            data_schema=vol.Schema({vol.Required("action"): vol.In(action_options)}),
        )

    async def async_step_bridge(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Create the bridge and assign it to a Home Assistant area."""
        if user_input is not None:
            self._bridge_name = str(
                user_input.get(CONF_BRIDGE_NAME) or DEFAULT_NAME
            ).strip() or DEFAULT_NAME
            self._area_id = str(user_input[CONF_AREA_ID])
            return await self.async_step_hyperion()

        return self.async_show_form(
            step_id="bridge",
            data_schema=_bridge_schema(),
        )

    async def _async_try_validate(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Run local field checks then a live WLED probe."""
        errors = _field_errors(user_input)
        if errors:
            return None, errors
        try:
            device = await validate_device(self.hass, user_input)
        except WLEDAPIError:
            return None, {"base": "cannot_connect"}
        except ValueError as err:
            code = str(err) or "unknown"
            if code in ("invalid_host",):
                return None, {CONF_HOST: code}
            if code in ("invalid_port",):
                return None, {CONF_PORT: code}
            return None, {"base": "unknown"}
        except Exception:  # noqa: BLE001 - surface as unknown in the form
            _LOGGER.exception("Unexpected error validating WLED device")
            return None, {"base": "unknown"}
        return device, {}

    async def _async_try_validate_hyperion(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Validate optional Hyperion config with a live read-only probe."""
        if not str(user_input.get(CONF_HYPERION_HOST) or "").strip():
            return None, {}
        try:
            config = await validate_hyperion(self.hass, user_input)
        except ValueError as err:
            code = str(err) or "unknown"
            if code == "invalid_host":
                return None, {CONF_HYPERION_HOST: "invalid_host"}
            if code == "invalid_port":
                return None, {CONF_HYPERION_PORT: "invalid_port"}
            if code == "invalid_instance":
                return None, {CONF_HYPERION_INSTANCE: "invalid_hyperion_instance"}
            return None, {"base": "unknown"}
        except HyperionConnectionError:
            return None, {"base": "hyperion_cannot_connect"}
        except HyperionAuthError:
            return None, {"base": "hyperion_unauthorized"}
        except HyperionInstanceError:
            return None, {CONF_HYPERION_INSTANCE: "invalid_hyperion_instance"}
        except HyperionAPIError:
            _LOGGER.exception("Unexpected Hyperion error validating bridge output")
            return None, {"base": "hyperion_error"}
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error validating Hyperion output")
            return None, {"base": "unknown"}
        return config, {}

    async def async_step_hyperion(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Optionally link the bridge to a Hyperion instance output."""
        errors: dict[str, str] = {}

        if user_input is not None:
            config, errors = await self._async_try_validate_hyperion(user_input)
            if not errors:
                self._hyperion = config
                return await self.async_step_first_device()

        return self.async_show_form(
            step_id="hyperion",
            data_schema=_hyperion_schema(),
            errors=errors,
            description_placeholders={"bridge": self._bridge_name},
        )

    async def async_step_first_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add the required first WLED member to a new bridge."""
        errors: dict[str, str] = {}

        if user_input is not None:
            device, errors = await self._async_try_validate(user_input)
            if device is not None:
                self._devices = merge_device(self._devices, device)
                await self.async_set_unique_id(
                    _bridge_unique_id(self._area_id, self._bridge_name)
                )
                self._abort_if_unique_id_configured()
                data = {
                    CONF_NAME: self._bridge_name,
                    CONF_AREA_ID: self._area_id,
                    CONF_DEVICES: self._devices,
                }
                if self._hyperion is not None:
                    data[CONF_HYPERION] = self._hyperion
                return self.async_create_entry(
                    title=self._bridge_name,
                    data=data,
                )

        return self.async_show_form(
            step_id="first_device",
            data_schema=_device_schema(),
            errors=errors,
            description_placeholders={"bridge": self._bridge_name},
        )

    async def async_step_assign_area(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Assign an existing bridge to a Home Assistant area."""
        if self._target_entry is None:
            return await self.async_step_user()

        if user_input is not None:
            data = dict(self._target_entry.data)
            data[CONF_AREA_ID] = str(user_input[CONF_AREA_ID])
            self.hass.config_entries.async_update_entry(
                self._target_entry,
                data=data,
            )
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(self._target_entry.entry_id)
            )
            return await self.async_step_existing_device()

        return self.async_show_form(
            step_id="assign_area",
            data_schema=vol.Schema(
                {vol.Required(CONF_AREA_ID): selector.AreaSelector()}
            ),
            description_placeholders={"bridge": self._target_entry.title},
        )

    async def async_step_existing_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add one WLED member to an existing bridge."""
        errors: dict[str, str] = {}
        bridge_name = self._target_entry.title if self._target_entry else DEFAULT_NAME

        if user_input is not None and self._target_entry is not None:
            device, errors = await self._async_try_validate(user_input)
            if device is not None and self._target_entry is not None:
                devices = merge_device(devices_from_entry(self._target_entry), device)
                _update_bridge_devices_and_schedule_reload(
                    self.hass, self._target_entry, devices
                )
                return self.async_abort(reason="wled_device_added")

        return self.async_show_form(
            step_id="existing_device",
            data_schema=_device_schema(),
            errors=errors,
            description_placeholders={"bridge": bridge_name},
        )


class WLEDHyperionBridgeOptionsFlow(config_entries.OptionsFlow):
    """Manage WLED members of an existing bridge."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Show the manage-devices menu."""
        if user_input is not None:
            if user_input[CONF_ACTION] == "remove_device":
                return await self.async_step_remove_device()
            if user_input[CONF_ACTION] == "hyperion":
                return await self.async_step_hyperion()
            if user_input[CONF_ACTION] == "external_hyperion":
                return await self.async_step_external_hyperion()
            if user_input[CONF_ACTION] == "behavior":
                return await self.async_step_behavior()
            return await self.async_step_add_device()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACTION, default="add_device"): vol.In(
                        {
                            "add_device": "Add a WLED device",
                            "remove_device": "Remove WLED devices",
                            "hyperion": "Hyperion output control",
                            "external_hyperion": "External Hyperion (PC)",
                            "behavior": "Realtime access when off",
                        }
                    )
                }
            ),
            description_placeholders={"bridge": self.config_entry.title},
        )

    async def async_step_hyperion(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Set, update or remove the Hyperion output control."""
        errors: dict[str, str] = {}
        current = self.config_entry.data.get(CONF_HYPERION)
        if not isinstance(current, dict):
            current = None

        if user_input is not None:
            if not str(user_input.get(CONF_HYPERION_HOST) or "").strip():
                _update_bridge_hyperion_and_schedule_reload(
                    self.hass, self.config_entry, None
                )
                return self.async_create_entry(title="", data={})
            try:
                config = await validate_hyperion(self.hass, user_input)
            except ValueError as err:
                code = str(err) or "unknown"
                if code == "invalid_host":
                    errors[CONF_HYPERION_HOST] = "invalid_host"
                elif code == "invalid_port":
                    errors[CONF_HYPERION_PORT] = "invalid_port"
                elif code == "invalid_instance":
                    errors[CONF_HYPERION_INSTANCE] = "invalid_hyperion_instance"
                else:
                    errors["base"] = "unknown"
            except HyperionConnectionError:
                errors["base"] = "hyperion_cannot_connect"
            except HyperionAuthError:
                errors["base"] = "hyperion_unauthorized"
            except HyperionInstanceError:
                errors[CONF_HYPERION_INSTANCE] = "invalid_hyperion_instance"
            except HyperionAPIError:
                _LOGGER.exception("Unexpected Hyperion error updating bridge output")
                errors["base"] = "hyperion_error"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error updating Hyperion output")
                errors["base"] = "unknown"
            else:
                _update_bridge_hyperion_and_schedule_reload(
                    self.hass, self.config_entry, config
                )
                return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="hyperion",
            data_schema=_hyperion_schema(current),
            errors=errors,
            description_placeholders={"bridge": self.config_entry.title},
        )

    async def async_step_external_hyperion(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Configure the optional external Hyperion output (for example a PC)."""
        errors: dict[str, str] = {}
        current = self.config_entry.data.get(CONF_EXTERNAL_HYPERION)
        if not isinstance(current, dict):
            current = None

        if user_input is not None:
            if not str(user_input.get(CONF_HYPERION_HOST) or "").strip():
                _update_bridge_external_hyperion_and_schedule_reload(
                    self.hass, self.config_entry, None
                )
                return self.async_create_entry(title="", data={})

            try:
                config = await validate_hyperion(
                    self.hass, user_input, request_timeout=3.0
                )
            except HyperionConnectionError:
                # The PC may be off while configuring. Save the normalized
                # config and let the coordinator retry at runtime.
                try:
                    config = normalize_hyperion_config(user_input)
                except ValueError as err:
                    code = str(err) or "unknown"
                    if code == "invalid_host":
                        errors[CONF_HYPERION_HOST] = "invalid_host"
                    elif code == "invalid_port":
                        errors[CONF_HYPERION_PORT] = "invalid_port"
                    elif code == "invalid_instance":
                        errors[CONF_HYPERION_INSTANCE] = "invalid_hyperion_instance"
                    else:
                        errors["base"] = "unknown"
                else:
                    _LOGGER.info(
                        "External Hyperion is not reachable; saving config for "
                        "runtime retry"
                    )
                    _update_bridge_external_hyperion_and_schedule_reload(
                        self.hass, self.config_entry, config
                    )
                    return self.async_create_entry(title="", data={})
            except ValueError as err:
                code = str(err) or "unknown"
                if code == "invalid_host":
                    errors[CONF_HYPERION_HOST] = "invalid_host"
                elif code == "invalid_port":
                    errors[CONF_HYPERION_PORT] = "invalid_port"
                elif code == "invalid_instance":
                    errors[CONF_HYPERION_INSTANCE] = "invalid_hyperion_instance"
                else:
                    errors["base"] = "unknown"
            except HyperionAuthError:
                errors["base"] = "hyperion_unauthorized"
            except HyperionInstanceError:
                errors[CONF_HYPERION_INSTANCE] = "invalid_hyperion_instance"
            except HyperionAPIError:
                _LOGGER.exception(
                    "Unexpected Hyperion error validating external output"
                )
                errors["base"] = "hyperion_error"
            except Exception:
                _LOGGER.exception("Unexpected error validating external Hyperion")
                errors["base"] = "unknown"
            else:
                _update_bridge_external_hyperion_and_schedule_reload(
                    self.hass, self.config_entry, config
                )
                return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="external_hyperion",
            data_schema=_hyperion_schema(current),
            errors=errors,
            description_placeholders={"bridge": self.config_entry.title},
        )

    async def async_step_behavior(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Configure what happens to WLED when the bridge is off."""
        if user_input is not None:
            _update_bridge_off_behavior_and_schedule_reload(
                self.hass,
                self.config_entry,
                str(user_input[CONF_OFF_BEHAVIOR]),
            )
            return self.async_create_entry(title="", data={})

        current = self.config_entry.data.get(CONF_OFF_BEHAVIOR, DEFAULT_OFF_BEHAVIOR)
        if current not in (OFF_BEHAVIOR_LOCK, OFF_BEHAVIOR_EXTERNAL):
            current = DEFAULT_OFF_BEHAVIOR
        return self.async_show_form(
            step_id="behavior",
            data_schema=_behavior_schema(current),
            description_placeholders={"bridge": self.config_entry.title},
        )

    async def async_step_add_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Add one WLED member to an existing bridge."""
        errors: dict[str, str] = {}

        if user_input is not None:
            field_errors = _field_errors(user_input)
            if field_errors:
                errors.update(field_errors)
            else:
                try:
                    device = await validate_device(self.hass, user_input)
                except WLEDAPIError:
                    errors["base"] = "cannot_connect"
                except ValueError as err:
                    code = str(err) or "unknown"
                    if code in ("invalid_host",):
                        errors[CONF_HOST] = code
                    elif code in ("invalid_port",):
                        errors[CONF_PORT] = code
                    else:
                        errors["base"] = "unknown"
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error validating WLED device")
                    errors["base"] = "unknown"
                else:
                    devices = merge_device(
                        devices_from_entry(self.config_entry), device
                    )
                    _update_bridge_devices_and_schedule_reload(
                        self.hass, self.config_entry, devices
                    )
                    return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="add_device",
            data_schema=_device_schema(),
            errors=errors,
            description_placeholders={"bridge": self.config_entry.title},
        )

    async def async_step_remove_device(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Remove WLED members from the bridge."""
        devices = devices_from_entry(self.config_entry)
        if not devices:
            return self.async_create_entry(title="", data={})

        if user_input is not None:
            selected = set(str(item) for item in user_input.get(CONF_REMOVE_IDS, []))
            remaining = remove_devices(devices, selected)
            if len(remaining) == len(devices):
                return self.async_show_form(
                    step_id="remove_device",
                    data_schema=self._remove_schema(devices),
                    errors={"base": "no_selection"},
                    description_placeholders={"bridge": self.config_entry.title},
                )
            if not remaining:
                return self.async_show_form(
                    step_id="remove_device",
                    data_schema=self._remove_schema(devices),
                    errors={"base": "keep_one_device"},
                    description_placeholders={"bridge": self.config_entry.title},
                )
            _update_bridge_devices_and_schedule_reload(
                self.hass, self.config_entry, remaining
            )
            return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="remove_device",
            data_schema=self._remove_schema(devices),
            description_placeholders={"bridge": self.config_entry.title},
        )

    def _remove_schema(self, devices: list[dict[str, Any]]) -> vol.Schema:
        """Build the multi-select schema for device removal."""
        options = {
            device["id"]: f"{device.get(CONF_NAME, device['id'])} "
            f"({device.get(CONF_HOST)}:{device.get(CONF_PORT)})"
            for device in devices
        }
        return vol.Schema(
            {
                vol.Required(CONF_REMOVE_IDS): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=key, label=label)
                            for key, label in options.items()
                        ],
                        multiple=True,
                    )
                )
            }
        )


def _update_bridge_devices_and_schedule_reload(
    hass: HomeAssistant,
    entry: config_entries.ConfigEntry,
    devices: list[dict[str, Any]],
) -> None:
    """Persist bridge WLED membership and schedule a bridge reload."""
    data = dict(entry.data)
    data[CONF_DEVICES] = devices
    hass.config_entries.async_update_entry(entry, data=data)
    hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))


def _update_bridge_hyperion_and_schedule_reload(
    hass: HomeAssistant,
    entry: config_entries.ConfigEntry,
    hyperion: dict[str, Any] | None,
) -> None:
    """Persist bridge Hyperion output control and schedule a reload."""
    data = dict(entry.data)
    if hyperion is None:
        data.pop(CONF_HYPERION, None)
    else:
        data[CONF_HYPERION] = hyperion
    hass.config_entries.async_update_entry(entry, data=data)
    hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))


def _update_bridge_external_hyperion_and_schedule_reload(
    hass: HomeAssistant,
    entry: config_entries.ConfigEntry,
    external_hyperion: dict[str, Any] | None,
) -> None:
    """Persist the external Hyperion endpoint and schedule a reload."""
    data = dict(entry.data)
    if external_hyperion is None:
        data.pop(CONF_EXTERNAL_HYPERION, None)
    else:
        data[CONF_EXTERNAL_HYPERION] = external_hyperion
    hass.config_entries.async_update_entry(entry, data=data)
    hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))


def _update_bridge_off_behavior_and_schedule_reload(
    hass: HomeAssistant,
    entry: config_entries.ConfigEntry,
    off_behavior: str,
) -> None:
    """Persist the realtime access mode and schedule a reload."""
    data = dict(entry.data)
    if off_behavior in (OFF_BEHAVIOR_LOCK, OFF_BEHAVIOR_EXTERNAL) and (
        off_behavior != DEFAULT_OFF_BEHAVIOR
    ):
        data[CONF_OFF_BEHAVIOR] = off_behavior
    else:
        data.pop(CONF_OFF_BEHAVIOR, None)
    hass.config_entries.async_update_entry(entry, data=data)
    hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
