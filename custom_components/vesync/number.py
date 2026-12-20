"""Support for VeSync numeric entities."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging

from pyvesync.base_devices.vesyncbasedevice import VeSyncBaseDevice
from pyvesync.device_container import DeviceContainer

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import _wfon_pending
from .common import (
    device_temp_as_c,
    device_temp_as_f,
    device_temp_unit_name,
    fryer_cook_status,
    fryer_setpoint_temperature,
    fryer_setpoint_time,
    fryer_settings_locked,
    fryer_start_cook,
    fryer_temperature_range,
    is_air_fryer,
    is_humidifier,
)
from .const import VS_DEVICES, VS_DISCOVERY
from .coordinator import VesyncConfigEntry, VeSyncDataCoordinator
from .entity import VeSyncBaseEntity

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1


def _mist_levels(device: VeSyncBaseDevice) -> list[int]:
    """Check if the device supports mist level adjustment."""
    if is_humidifier(device):
        return device.mist_levels
    raise HomeAssistantError("Device does not support mist level adjustment.")


def _set_mist_level(device: VeSyncBaseDevice, value: float) -> Awaitable[bool]:
    """Set mist level on humidifier."""
    if is_humidifier(device):
        return device.set_mist_level(int(value))
    raise HomeAssistantError("Device does not support mist level adjustment.")



_ACTIVE_COOK_STATES = ("cooking", "preheating", "heating", "ready")


def _is_cooking(device) -> bool:
    return fryer_cook_status(device) in _ACTIVE_COOK_STATES


def _check_settings_editable(device) -> None:
    """Reject live setting changes where the fryer needs physical confirmation."""
    if fryer_settings_locked(device):
        raise HomeAssistantError("End the current cooking session before changing its settings.")


def _temperature_value(device) -> int:
    """Return the active setpoint or the pending setpoint in the device unit."""
    value = fryer_setpoint_temperature(device) if _is_cooking(device) else None
    if value is None:
        value = _wfon_pending.get(device, "temp_f")
        if device_temp_unit_name(device) == "celsius":
            value = (value - 32) * 5 / 9
    lower, upper = fryer_temperature_range(device)
    return min(upper, max(lower, round(value)))


def _cooking_time_value(device) -> int:
    """Return the active duration or the staged duration in minutes."""
    value = fryer_setpoint_time(device) if _is_cooking(device) else None
    return max(1, int(value) // 60) if value else _wfon_pending.get(device, "time_min")


def _current_time_min(device) -> int:
    rem = getattr(device.state, "cook_last_time", None)
    return max(1, int(rem) // 60) if rem else int(_wfon_pending.get(device, "time_min"))


def _current_temp_c(device) -> float:
    c = getattr(device.state, "cook_set_temp", None)
    if c is not None:
        return device_temp_as_c(device, c)
    return (_wfon_pending.get(device, "temp_f") - 32) * 5 / 9


def _current_preset(device) -> str:
    return getattr(device.state, "cook_mode", None) or _wfon_pending.get(device, "preset")


async def _wfon_stage_temp(device, value: float) -> bool:
    _check_settings_editable(device)
    lower, upper = fryer_temperature_range(device)
    if not lower <= value <= upper:
        raise HomeAssistantError(f"Temperature must be between {lower:g} and {upper:g} degrees.")
    value = round(value)
    temp_f = device_temp_as_f(device, value)
    temp_c = device_temp_as_c(device, value)
    if not _is_cooking(device):
        _wfon_pending.set(device, "temp_f", temp_f)
        return True
    if not await fryer_start_cook(
        device,
        temp_c,
        _current_time_min(device),
        _current_preset(device),
    ):
        return False
    _wfon_pending.set(device, "temp_f", temp_f)
    return True


async def _wfon_stage_time(device, value: float) -> bool:
    _check_settings_editable(device)
    if not 1 <= value <= 60:
        raise HomeAssistantError("Cooking time must be between 1 and 60 minutes.")
    if not _is_cooking(device):
        _wfon_pending.set(device, "time_min", int(value))
        return True
    if not await fryer_start_cook(
        device,
        _current_temp_c(device),
        int(value),
        _current_preset(device),
    ):
        return False
    _wfon_pending.set(device, "time_min", int(value))
    return True


@dataclass(frozen=True, kw_only=True)
class VeSyncNumberEntityDescription(NumberEntityDescription):
    """Class to describe a Vesync number entity."""

    exists_fn: Callable[[VeSyncBaseDevice], bool] = lambda _: True
    value_fn: Callable[[VeSyncBaseDevice], float]
    native_min_value_fn: Callable[[VeSyncBaseDevice], float]
    native_max_value_fn: Callable[[VeSyncBaseDevice], float]
    set_value_fn: Callable[[VeSyncBaseDevice, float], Awaitable[bool]]


NUMBER_DESCRIPTIONS: list[VeSyncNumberEntityDescription] = [
    VeSyncNumberEntityDescription(
        key="mist_level",
        translation_key="mist_level",
        native_min_value_fn=lambda device: min(_mist_levels(device)),
        native_max_value_fn=lambda device: max(_mist_levels(device)),
        native_step=1,
        mode=NumberMode.SLIDER,
        exists_fn=is_humidifier,
        set_value_fn=_set_mist_level,
        value_fn=lambda device: device.state.mist_virtual_level,
    ),
    VeSyncNumberEntityDescription(
        key="cook_temp",
        translation_key="cook_temp",
        device_class=NumberDeviceClass.TEMPERATURE,
        native_min_value_fn=lambda device: fryer_temperature_range(device)[0],
        native_max_value_fn=lambda device: fryer_temperature_range(device)[1],
        native_step=1,
        mode=NumberMode.BOX,
        exists_fn=lambda device: is_air_fryer(device) and hasattr(device, "set_mode_from_recipe"),
        value_fn=_temperature_value,
        set_value_fn=_wfon_stage_temp,
    ),
    VeSyncNumberEntityDescription(
        key="cook_time",
        translation_key="cook_time",
        native_unit_of_measurement="min",
        native_min_value_fn=lambda _: 1.0,
        native_max_value_fn=lambda _: 60.0,
        native_step=1,
        mode=NumberMode.BOX,
        exists_fn=lambda device: is_air_fryer(device) and hasattr(device, "set_mode_from_recipe"),
        value_fn=_cooking_time_value,
        set_value_fn=_wfon_stage_time,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: VesyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up number entities."""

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
    """Add number entities."""

    async_add_entities(
        VeSyncNumberEntity(dev, description, coordinator)
        for dev in devices
        for description in NUMBER_DESCRIPTIONS
        if description.exists_fn(dev)
    )


class VeSyncNumberEntity(VeSyncBaseEntity, NumberEntity):
    """A class to set numeric options on Vesync device."""

    entity_description: VeSyncNumberEntityDescription

    def __init__(
        self,
        device: VeSyncBaseDevice,
        description: VeSyncNumberEntityDescription,
        coordinator: VeSyncDataCoordinator,
    ) -> None:
        """Initialize the VeSync number device."""
        super().__init__(device, coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{super().unique_id}-{description.key}"

    @property
    def native_value(self) -> float:
        """Return the value reported by the number."""
        return self.entity_description.value_fn(self.device)

    @property
    def native_min_value(self) -> float:
        """Return the value reported by the number."""
        return self.entity_description.native_min_value_fn(self.device)

    @property
    def native_max_value(self) -> float:
        """Return the value reported by the number."""
        return self.entity_description.native_max_value_fn(self.device)

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Expose temperature limits and values in the fryer's native unit."""
        if self.entity_description.key == "cook_temp":
            if device_temp_unit_name(self.device) == "celsius":
                return UnitOfTemperature.CELSIUS
            return UnitOfTemperature.FAHRENHEIT
        return self.entity_description.native_unit_of_measurement

    async def async_set_native_value(self, value: float) -> None:
        """Set new value."""
        if not await self.entity_description.set_value_fn(self.device, value):
            raise HomeAssistantError(self.device.last_response.message)
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()
