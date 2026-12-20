"""Common utilities for VeSync Component."""

import logging
from dataclasses import replace as _dc_replace
from typing import TypeGuard

from pyvesync.base_devices import VeSyncHumidifier
from pyvesync.base_devices.fan_base import VeSyncFanBase
from pyvesync.base_devices.fryer_base import VeSyncFryer
from pyvesync.base_devices.outlet_base import VeSyncOutlet
from pyvesync.base_devices.purifier_base import VeSyncPurifier
from pyvesync.base_devices.vesyncbasedevice import VeSyncBaseDevice
from pyvesync.const import AirFryerPresets as _AirFryerPresets, ProductTypes
from pyvesync.devices.vesynckitchen import VeSyncTurboBlazeFryer
from pyvesync.devices.vesyncswitch import VeSyncWallSwitch
from pyvesync.utils.errors import ErrorTypes, ResponseInfo, VeSyncError
from pyvesync.utils.helpers import Helpers

_LOGGER = logging.getLogger(__name__)


def rgetattr(obj: object, attr: str) -> object | str | None:
    """Return a string in the form word.1.2.3 and return the item as 3. Note that this last value could be in a dict as well."""
    _this_func = rgetattr
    sp = attr.split(".", 1)
    if len(sp) == 1:
        left, right = sp[0], ""
    else:
        left, right = sp

    if isinstance(obj, dict):
        obj = obj.get(left)
    elif hasattr(obj, left):
        obj = getattr(obj, left)
    else:
        return None

    if right:
        obj = _this_func(obj, right)

    return obj


def is_humidifier(device: VeSyncBaseDevice) -> TypeGuard[VeSyncHumidifier]:
    """Check if the device represents a humidifier."""

    return device.product_type == ProductTypes.HUMIDIFIER


def is_fan(device: VeSyncBaseDevice) -> TypeGuard[VeSyncFanBase]:
    """Check if the device represents a fan."""

    return device.product_type == ProductTypes.FAN


def is_outlet(device: VeSyncBaseDevice) -> TypeGuard[VeSyncOutlet]:
    """Check if the device represents an outlet."""

    return device.product_type == ProductTypes.OUTLET


def is_wall_switch(device: VeSyncBaseDevice) -> TypeGuard[VeSyncWallSwitch]:
    """Check if the device represents a wall switch, note this doessn't include dimming switches."""
    if device.product_type != ProductTypes.SWITCH:
        return False

    return getattr(device, "supports_dimmable", False) is False


def is_purifier(device: VeSyncBaseDevice) -> TypeGuard[VeSyncPurifier]:
    """Check if the device represents an air purifier."""

    return device.product_type == ProductTypes.PURIFIER


def is_air_fryer(device: VeSyncBaseDevice) -> TypeGuard[VeSyncFryer]:
    """Check if the device represents an air fryer."""

    return device.product_type == ProductTypes.AIR_FRYER


# -- Air-fryer cook helpers (TurboBlaze / Dual Blaze native interface) -----
# Both display form ("Air Fry") and API form ("AirFry") accepted so we can
# round-trip between the select entity's option names and what the device
# state reports.
_FRYER_PRESET_BY_NAME = {
    "Air Fry":      _AirFryerPresets.air_fry,    "AirFry":       _AirFryerPresets.air_fry,
    "Broil":        _AirFryerPresets.broil,
    "Roast":        _AirFryerPresets.roast,
    "Bake":         _AirFryerPresets.bake,
    "Reheat":       _AirFryerPresets.reheat,
    "Steak":        _AirFryerPresets.steak,
    "Seafood":      _AirFryerPresets.seafood,
    "Veggies":      _AirFryerPresets.veggies,
    "French Fries": _AirFryerPresets.french_fries, "FrenchFries":  _AirFryerPresets.french_fries,
    "Frozen":       _AirFryerPresets.frozen,
    "Chicken":      _AirFryerPresets.chicken,
}


def requires_physical_start(device: VeSyncBaseDevice) -> bool:
    """Whether this fryer's EU region requires confirmation on the appliance."""
    return (
        isinstance(device, VeSyncTurboBlazeFryer)
        and (getattr(device, "device_region", None) or "").upper() == "EU"
    )


def fryer_cook_status(device: VeSyncFryer) -> str | None:
    """Distinguish a prepared EU fryer from a stopped cook.

    The pinned pyvesync version maps the API's ready status to cookStop.
    Recover ready from the response already saved during the normal poll.
    """
    status = device.state.cook_status
    if (
        requires_physical_start(device)
        and status in ("cookStop", "standby", None)
        and _reported_cook_status(device) == "ready"
    ):
        return "ready"
    return status


def _reported_cook_status(device: VeSyncFryer) -> str | None:
    """Return the status from a successful bypassV2 status response."""
    response = rgetattr(device, "last_response.response_data")
    if rgetattr(response, "code") == 0 and rgetattr(response, "result.code") == 0:
        return rgetattr(response, "result.result.cookStatus")
    return None


def fryer_session_active(device: VeSyncFryer) -> bool:
    """Keep the cooking switch on while a program can be cancelled."""
    status = fryer_cook_status(device)
    if status in ("cooking", "preheating", "heating", "ready"):
        return True
    return requires_physical_start(device) and status in (
        "cookStop", "pullOut", "preheatStop", "preheatEnd", "cookEnd"
    )


def _fryer_command_error(device: VeSyncFryer, message: str) -> bool:
    """Set a meaningful local error without discarding the last device status."""
    device.last_response = ResponseInfo(
        name="FRYER_COMMAND_ERROR",
        error_type=ErrorTypes.REQUEST_ERROR,
        message=message,
        response_data=rgetattr(device, "last_response.response_data"),
    )
    return False


async def _prepare_eu_cook(device: VeSyncTurboBlazeFryer, recipe) -> bool:
    """Prepare only from a freshly confirmed standby state."""
    await device.update()
    status = _reported_cook_status(device)
    if status in ("ready", "cooking", "heating", "preheating", "keeping"):
        return True
    if status is None:
        return _fryer_command_error(device, "Could not confirm the air fryer's current status.")
    if status != "standby":
        return _fryer_command_error(device, "Cancel the current program before preparing a new one.")

    # The pinned library does not expose readyStart as a public parameter.
    payload = device._build_cook_request(recipe).to_dict()
    payload["readyStart"] = True
    response = await device.call_bypassv2_api(payload_method="startCook", data=payload)
    result = Helpers.process_dev_response(_LOGGER, "prepare_cook", device, response)
    if result is not None:
        # Refresh after acceptance so rapid UI interactions see the prepared
        # program even if the coordinator's refresh is debounced.
        try:
            await device.update()
        except VeSyncError:
            _LOGGER.debug("Could not refresh the prepared fryer after preparation")
        return True

    # Older pyvesync versions discard unrecognised error codes. Preserve the
    # actual code for diagnosis without logging the complete cloud response.
    if device.last_response and device.last_response.code is None:
        for path in ("code", "result.code", "result.result.code"):
            code = rgetattr(response, path)
            if isinstance(code, int) and code != 0:
                device.last_response.code = code
                device.last_response.message = f"VeSync rejected the recipe (code {code})."
                _LOGGER.warning("Air fryer preparation rejected with code %s", code)
                break
    return False


async def fryer_start_cook(
    device: VeSyncFryer, set_temp_c: float, set_time_min: int, preset: str = "Air Fry"
) -> bool:
    """Start or prepare a recipe using the device's native temperature unit."""
    template = _FRYER_PRESET_BY_NAME.get(preset, _AirFryerPresets.air_fry)
    # TurboBlaze builds its payload using the device's tempUnit and sends
    # recipe.target_temp verbatim. Keep the value in that same unit.
    unit = device_temp_unit_name(device)
    if unit == "celsius":
        target_temp, recipe_unit = round(set_temp_c), "c"
    else:
        target_temp, recipe_unit = round(set_temp_c * 9 / 5 + 32), "f"
    minimum, maximum = fryer_temperature_range(device)
    if not minimum <= target_temp <= maximum:
        return _fryer_command_error(
            device, f"Temperature must be between {minimum:g} and {maximum:g} °{recipe_unit.upper()}."
        )
    if not 1 <= set_time_min <= 60:
        return _fryer_command_error(device, "Cooking time must be between 1 and 60 minutes.")
    cook_time_sec = int(set_time_min * 60)
    recipe = _dc_replace(
        template, target_temp=target_temp, temp_unit=recipe_unit, cook_time=cook_time_sec
    )
    if requires_physical_start(device):
        return await _prepare_eu_cook(device, recipe)
    return await device.set_mode_from_recipe(recipe)


async def fryer_end_cook(device) -> bool:
    """End the current cook on an air fryer."""
    if requires_physical_start(device):
        try:
            await device.update()
        except VeSyncError:
            # A failed status poll must not prevent an explicit stop request.
            pass
        else:
            if _reported_cook_status(device) == "standby":
                return True
    return await device.end()


# pyvesync 3.4+ stores fryer state in the device's native API units
# (Fahrenheit + seconds for US TurboBlaze/Dual Blaze fryers). The
# integration's helpers and entity descriptions historically assumed
# normalized units. These helpers bridge the gap.

def device_temp_unit_name(device) -> str | None:
    """Return 'celsius' or 'fahrenheit' for the device's temp unit, or None."""
    unit = getattr(device, "temp_unit", None)
    if unit is None:
        return None
    name = getattr(unit, "name", None)
    name = str(name if name is not None else unit).lower()
    return {"c": "celsius", "f": "fahrenheit"}.get(name, name)


def fryer_temperature_range(device: VeSyncFryer) -> tuple[int, int]:
    """Return the model's cooking temperature limits in its native unit."""
    if device_temp_unit_name(device) == "celsius":
        return device.min_temp_c, device.max_temp_c
    return device.min_temp_f, device.max_temp_f


def fryer_settings_locked(device: VeSyncFryer) -> bool:
    """Whether changing settings would need to replace a physical-confirmation cook."""
    return requires_physical_start(device) and fryer_cook_status(device) != "standby"


def fryer_ready_step(device: VeSyncFryer) -> dict | None:
    """Read the prepared program's recipe from the normal status response."""
    if not requires_physical_start(device) or _reported_cook_status(device) != "ready":
        return None
    result = rgetattr(device, "last_response.response_data.result.result")
    steps = result.get("stepArray")
    index = result.get("stepIndex")
    if isinstance(steps, list) and isinstance(index, int) and 0 <= index < len(steps):
        return steps[index] if isinstance(steps[index], dict) else None
    return None


def fryer_setpoint_temperature(device: VeSyncFryer) -> float | None:
    """Return the active setpoint in the device temperature unit."""
    if requires_physical_start(device) and fryer_cook_status(device) == "ready":
        step = fryer_ready_step(device)
        value = step.get("cookTemp") if step else None
        if not isinstance(value, (int, float)):
            return None
        reported_unit = rgetattr(device, "last_response.response_data.result.result.tempUnit")
        unit = device_temp_unit_name(device)
        if unit == "celsius" and reported_unit == "f":
            return (value - 32) * 5 / 9
        if unit == "fahrenheit" and reported_unit == "c":
            return value * 9 / 5 + 32
        return value
    return getattr(device.state, "cook_set_temp", None)


def fryer_setpoint_time(device: VeSyncFryer) -> int | None:
    """Return the active program duration in seconds."""
    if requires_physical_start(device) and fryer_cook_status(device) == "ready":
        step = fryer_ready_step(device)
        value = step.get("cookSetTime") if step else None
        return device.convert_time_for_state(value) if isinstance(value, int) else None
    return getattr(device.state, "cook_set_time", None)


def device_temp_as_f(device, value):
    """Convert a temperature value from the device's native unit to Fahrenheit."""
    if value is None:
        return None
    if device_temp_unit_name(device) == "celsius":
        return float(value) * 9 / 5 + 32
    return float(value)


def device_temp_as_c(device, value):
    """Convert a temperature value from the device's native unit to Celsius."""
    if value is None:
        return None
    if device_temp_unit_name(device) == "fahrenheit":
        return (float(value) - 32) * 5 / 9
    return float(value)


# Inverse of _FRYER_PRESET_BY_NAME for entities that need to map a
# device-reported cook_mode value back to the SELECT entity's option
# label. Only the camelCase mismatches need explicit entries;
# identical names (Broil, Roast, Bake, Reheat, Steak, Seafood, Veggies,
# Frozen, Chicken) pass through.
_COOK_MODE_TO_PRESET_NAME = {
    "AirFry":      "Air Fry",
    "FrenchFries": "French Fries",
}

# Set of pyvesync cook_mode values that map to a known display preset
# (built once from _FRYER_PRESET_BY_NAME so additions stay in sync).
_KNOWN_FRYER_COOK_MODES = {r.cook_mode for r in _FRYER_PRESET_BY_NAME.values()}


def fryer_display_preset(device):
    """Return the SELECT option label for the device's current cook_mode,
    or None if cook_mode is missing / does not map (e.g. 'normal', 'Custom').
    """
    if requires_physical_start(device) and fryer_cook_status(device) == "ready":
        step = fryer_ready_step(device)
        cm = step.get("mode") if step else None
    else:
        cm = getattr(getattr(device, "state", None), "cook_mode", None)
    if not cm:
        return None
    if cm in _COOK_MODE_TO_PRESET_NAME:
        return _COOK_MODE_TO_PRESET_NAME[cm]
    if cm in _KNOWN_FRYER_COOK_MODES:
        return cm
    return None
