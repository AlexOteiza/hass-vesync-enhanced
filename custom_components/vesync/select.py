"""Support for VeSync numeric entities."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging

from pyvesync.base_devices import VeSyncBaseDevice
from pyvesync.device_container import DeviceContainer

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import _wfon_pending
from .common import (
    device_temp_as_f,
    device_temp_unit_name,
    fryer_cook_status,
    fryer_display_preset,
    fryer_settings_locked,
    fryer_start_cook,
    fryer_temperature_range,
    is_air_fryer,
    is_humidifier,
    is_outlet,
    is_purifier,
)
from .const import (
    HUMIDIFIER_NIGHT_LIGHT_LEVEL_BRIGHT,
    HUMIDIFIER_NIGHT_LIGHT_LEVEL_DIM,
    HUMIDIFIER_NIGHT_LIGHT_LEVEL_OFF,
    OUTLET_NIGHT_LIGHT_LEVEL_AUTO,
    OUTLET_NIGHT_LIGHT_LEVEL_OFF,
    OUTLET_NIGHT_LIGHT_LEVEL_ON,
    PURIFIER_NIGHT_LIGHT_LEVEL_DIM,
    PURIFIER_NIGHT_LIGHT_LEVEL_OFF,
    PURIFIER_NIGHT_LIGHT_LEVEL_ON,
    VS_DEVICES,
    VS_DISCOVERY,
)
from .coordinator import VesyncConfigEntry, VeSyncDataCoordinator
from .entity import VeSyncBaseEntity

_LOGGER = logging.getLogger(__name__)

VS_TO_HA_HUMIDIFIER_NIGHT_LIGHT_LEVEL_MAP = {
    100: HUMIDIFIER_NIGHT_LIGHT_LEVEL_BRIGHT,
    50: HUMIDIFIER_NIGHT_LIGHT_LEVEL_DIM,
    0: HUMIDIFIER_NIGHT_LIGHT_LEVEL_OFF,
}

HA_TO_VS_HUMIDIFIER_NIGHT_LIGHT_LEVEL_MAP = {
    v: k for k, v in VS_TO_HA_HUMIDIFIER_NIGHT_LIGHT_LEVEL_MAP.items()
}

PARALLEL_UPDATES = 1


def _set_humidifier_nightlight(device: VeSyncBaseDevice, *args) -> Awaitable[bool]:
    """Toggle humidifier nightlight on."""
    if is_humidifier(device):
        return device.set_nightlight_brightness(*args)
    raise HomeAssistantError("Device does not support toggling nightlight.")


def _toggle_purifier_nightlight(device: VeSyncBaseDevice, *args) -> Awaitable[bool]:
    """Toggle air purifier nightlight on."""
    if is_purifier(device):
        return device.set_nightlight_mode(*args)
    raise HomeAssistantError("Device does not support toggling nightlight.")


def _toggle_outlet_nightlight(device: VeSyncBaseDevice, *args) -> Awaitable[bool]:
    """Toggle outlet nightlight on."""
    if is_outlet(device) and device.supports_nightlight:
        return device.set_nightlight_state(*args)
    raise HomeAssistantError("Device does not support toggling nightlight.")



_ACTIVE_COOK_STATES = ("cooking", "preheating", "heating", "ready")


async def _wfon_stage_preset(device, preset: str) -> bool:
    """Stage preset and its defaults. If cooking, restart with the new preset's settings.

    A preset change is an explicit choice — the preset's default temp/time are
    used (this DOES reset time progress, by design).
    """
    if fryer_settings_locked(device):
        raise HomeAssistantError("End the current cooking session before changing its settings.")
    temp_f, time_min = _WFON_PRESET_DEFAULTS[preset]
    native_temp = (temp_f - 32) * 5 / 9 if device_temp_unit_name(device) == "celsius" else temp_f
    lower, upper = fryer_temperature_range(device)
    native_temp = min(upper, max(lower, round(native_temp)))
    temp_f = device_temp_as_f(device, native_temp)
    if fryer_cook_status(device) in _ACTIVE_COOK_STATES and not await fryer_start_cook(
        device, (temp_f - 32) * 5 / 9, time_min, preset
    ):
        return False
    _wfon_pending.set(device, "preset", preset)
    _wfon_pending.set(device, "temp_f", temp_f)
    _wfon_pending.set(device, "time_min", time_min)
    return True


def _wfon_current_preset(device) -> str:
    """Return the active preset or the staged preset while idle."""
    if fryer_cook_status(device) in _ACTIVE_COOK_STATES:
        active = fryer_display_preset(device)
        if active is not None:
            return active
    return _wfon_pending.get(device, "preset")


_WFON_PRESET_DEFAULTS = {  # name: (temp_f, time_min), bounded to the model's range
    "Air Fry":      (375, 15),
    "Broil":        (450, 12),
    "Roast":        (380, 30),
    "Bake":         (340, 30),
    "Reheat":       (280, 10),
    "Steak":        (400,  9),
    "Seafood":      (375,  6),
    "Veggies":      (375, 10),
    "French Fries": (400, 18),
    "Frozen":       (400, 17),
    "Chicken":      (380, 25),
}

_WFON_PRESETS = list(_WFON_PRESET_DEFAULTS.keys())



@dataclass(frozen=True, kw_only=True)
class VeSyncSelectEntityDescription(SelectEntityDescription):
    """Class to describe a Vesync select entity."""

    exists_fn: Callable[[VeSyncBaseDevice], bool]
    current_option_fn: Callable[[VeSyncBaseDevice], str]
    select_option_fn: Callable[[VeSyncBaseDevice, str], Awaitable[bool]]


SELECT_DESCRIPTIONS: list[VeSyncSelectEntityDescription] = [
    # night_light for humidifier
    VeSyncSelectEntityDescription(
        key="night_light_level",
        translation_key="night_light_level",
        options=list(VS_TO_HA_HUMIDIFIER_NIGHT_LIGHT_LEVEL_MAP.values()),
        icon="mdi:brightness-6",
        exists_fn=lambda device: is_humidifier(device) and device.supports_nightlight,
        # The select_option service framework ensures that only options specified are
        # accepted. ServiceValidationError gets raised for invalid value.
        select_option_fn=lambda device, value: _set_humidifier_nightlight(
            device, HA_TO_VS_HUMIDIFIER_NIGHT_LIGHT_LEVEL_MAP.get(value, 0)
        ),
        # Reporting "off" as the choice for unhandled level.
        current_option_fn=lambda device: VS_TO_HA_HUMIDIFIER_NIGHT_LIGHT_LEVEL_MAP.get(
            device.state.nightlight_brightness,
            HUMIDIFIER_NIGHT_LIGHT_LEVEL_OFF,
        ),
    ),
    # night_light for air purifiers
    VeSyncSelectEntityDescription(
        key="night_light_level",
        translation_key="night_light_level",
        options=[
            PURIFIER_NIGHT_LIGHT_LEVEL_OFF,
            PURIFIER_NIGHT_LIGHT_LEVEL_DIM,
            PURIFIER_NIGHT_LIGHT_LEVEL_ON,
        ],
        icon="mdi:brightness-6",
        exists_fn=lambda device: is_purifier(device) and device.supports_nightlight,
        select_option_fn=_toggle_purifier_nightlight,
        current_option_fn=lambda device: device.state.nightlight_status,
    ),
    # night_light for outlets
    VeSyncSelectEntityDescription(
        key="night_light_level",
        translation_key="night_light_level",
        options=[
            OUTLET_NIGHT_LIGHT_LEVEL_OFF,
            OUTLET_NIGHT_LIGHT_LEVEL_ON,
            OUTLET_NIGHT_LIGHT_LEVEL_AUTO,
        ],
        icon="mdi:brightness-6",
        exists_fn=lambda device: is_outlet(device) and device.supports_nightlight,
        select_option_fn=_toggle_outlet_nightlight,
        current_option_fn=lambda device: device.state.nightlight_status,
    ),
    VeSyncSelectEntityDescription(
        key="cook_preset",
        translation_key="cook_preset",
        options=_WFON_PRESETS,
        icon="mdi:chef-hat",
        exists_fn=lambda device: is_air_fryer(device) and hasattr(device, "set_mode_from_recipe"),
        select_option_fn=_wfon_stage_preset,
        current_option_fn=_wfon_current_preset,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: VesyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up select entities."""

    coordinator = config_entry.runtime_data

    @callback
    def discover(devices: list[VeSyncBaseDevice]) -> None:
        """Add new devices to platform."""
        _setup_entities(devices, async_add_entities, coordinator)

    config_entry.async_on_unload(
        async_dispatcher_connect(hass, VS_DISCOVERY.format(VS_DEVICES), discover)
    )

    _setup_entities(
        config_entry.runtime_data.manager.devices, async_add_entities, coordinator
    )


@callback
def _setup_entities(
    devices: DeviceContainer | list[VeSyncBaseDevice],
    async_add_entities: AddConfigEntryEntitiesCallback,
    coordinator: VeSyncDataCoordinator,
) -> None:
    """Add select entities."""

    async_add_entities(
        VeSyncSelectEntity(dev, description, coordinator)
        for dev in devices
        for description in SELECT_DESCRIPTIONS
        if description.exists_fn(dev)
    )


class VeSyncSelectEntity(VeSyncBaseEntity, SelectEntity):
    """A class to set numeric options on Vesync device."""

    entity_description: VeSyncSelectEntityDescription

    def __init__(
        self,
        device: VeSyncBaseDevice,
        description: VeSyncSelectEntityDescription,
        coordinator: VeSyncDataCoordinator,
    ) -> None:
        """Initialize the VeSync select device."""
        super().__init__(device, coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{super().unique_id}-{description.key}"

    @property
    def current_option(self) -> str | None:
        """Return an option."""
        return self.entity_description.current_option_fn(self.device)

    async def async_select_option(self, option: str) -> None:
        """Set an option."""
        if not await self.entity_description.select_option_fn(self.device, option):
            raise HomeAssistantError(self.device.last_response.message)
        self.async_write_ha_state()
        # Notify other entities (numbers) so they re-evaluate value_fn (e.g. when a
        # preset selection also stages new temp/time pending values).
        self.coordinator.async_update_listeners()
