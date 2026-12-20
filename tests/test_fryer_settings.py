"""Offline regression tests for the air-fryer number and select controls."""

from dataclasses import dataclass
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pyvesync.const import TemperatureUnits
from pyvesync.devices.vesynckitchen import VeSyncTurboBlazeFryer


class HomeAssistantError(Exception):
    pass


@dataclass(frozen=True, kw_only=True)
class NumberEntityDescription:
    key: str
    translation_key: str
    device_class: str | None = None
    native_unit_of_measurement: str | None = None
    native_step: int = 1
    mode: str = "box"


@dataclass(frozen=True, kw_only=True)
class SelectEntityDescription:
    key: str
    translation_key: str
    options: list[str]
    icon: str | None = None


class VeSyncBaseEntity:
    unique_id = "test-fryer"

    def __init__(self, device, coordinator):
        self.device = device
        self.coordinator = coordinator


def load_platforms():
    """Load the real integration modules with a minimal HA interface for tests."""
    package_name = "vesync_settings_test"
    package = ModuleType(package_name)
    package.__path__ = [str(Path(__file__).parents[1] / "custom_components/vesync")]
    stubs = {package_name: package}

    def stub(name, **attributes):
        module = ModuleType(name)
        module.__dict__.update(attributes)
        stubs[name] = module

    stub(
        "homeassistant.components.number",
        NumberDeviceClass=SimpleNamespace(TEMPERATURE="temperature"),
        NumberEntity=type("NumberEntity", (), {}),
        NumberEntityDescription=NumberEntityDescription,
        NumberMode=SimpleNamespace(BOX="box", SLIDER="slider"),
    )
    stub(
        "homeassistant.components.select",
        SelectEntity=type("SelectEntity", (), {}),
        SelectEntityDescription=SelectEntityDescription,
    )
    stub("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
    stub("homeassistant.const", UnitOfTemperature=SimpleNamespace(CELSIUS="°C", FAHRENHEIT="°F"))
    stub("homeassistant.exceptions", HomeAssistantError=HomeAssistantError)
    stub("homeassistant.helpers.dispatcher", async_dispatcher_connect=Mock())
    stub("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=object)
    stub(f"{package_name}.coordinator", VesyncConfigEntry=object, VeSyncDataCoordinator=object)
    stub(f"{package_name}.entity", VeSyncBaseEntity=VeSyncBaseEntity)

    with patch.dict(sys.modules, stubs):
        number = importlib.import_module(f"{package_name}.number")
        select = importlib.import_module(f"{package_name}.select")
    return number, select


number, select = load_platforms()


def make_fryer(region="EU", unit=TemperatureUnits.CELSIUS):
    device = Mock(spec=VeSyncTurboBlazeFryer)
    device.cid = "test-fryer"
    device.device_region = region
    device.temp_unit = unit
    device.min_temp_c, device.max_temp_c = 80, 205
    device.min_temp_f, device.max_temp_f = 175, 400
    device.last_response = None
    # pyvesync may retain recipe fields from an earlier cook after returning to standby.
    device.state = SimpleNamespace(cook_status="standby", cook_mode="Roast", cook_set_temp=180, cook_set_time=600)
    device.convert_time_for_state.side_effect = lambda value: value
    return device


class FryerSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        number._wfon_pending._PENDING.clear()
        self.device = make_fryer()
        self.temp = next(item for item in number.NUMBER_DESCRIPTIONS if item.key == "cook_temp")
        self.duration = next(item for item in number.NUMBER_DESCRIPTIONS if item.key == "cook_time")
        self.preset = next(item for item in select.SELECT_DESCRIPTIONS if item.key == "cook_preset")

    async def test_celsius_limits_and_exact_temperature(self):
        entity = number.VeSyncNumberEntity(self.device, self.temp, Mock())
        self.assertEqual(entity.native_unit_of_measurement, "°C")
        self.assertEqual((entity.native_min_value, entity.native_max_value), (80, 205))
        self.assertEqual(self.temp.native_step, 1)
        with patch.object(number, "fryer_start_cook", new_callable=AsyncMock) as start:
            self.assertTrue(await self.temp.set_value_fn(self.device, 100))
            self.assertEqual(entity.native_value, 100)
            self.assertEqual(number._wfon_pending.get(self.device, "temp_f"), 212)
            with self.assertRaises(HomeAssistantError):
                await self.temp.set_value_fn(self.device, 70)
            self.assertEqual(entity.native_value, 100)
            start.assert_not_awaited()

    async def test_preset_defaults_stay_within_european_range(self):
        self.assertTrue(await self.preset.select_option_fn(self.device, "Broil"))
        self.assertEqual(self.temp.value_fn(self.device), 205)
        self.assertEqual(self.duration.value_fn(self.device), 12)
        self.assertEqual(self.preset.current_option_fn(self.device), "Broil")
        self.assertEqual(number._wfon_pending.get(self.device, "temp_f"), 401)

    async def test_ready_readback_and_settings_lock(self):
        self.device.state.cook_status = "cookStop"
        self.device.last_response = SimpleNamespace(response_data={
            "code": 0,
            "result": {"code": 0, "result": {
                "cookStatus": "ready", "tempUnit": "c", "stepIndex": 0,
                "stepArray": [{"mode": "AirFry", "cookTemp": 100, "cookSetTime": 900}],
            }},
        })
        self.assertEqual(self.temp.value_fn(self.device), 100)
        self.assertEqual(self.duration.value_fn(self.device), 15)
        self.assertEqual(self.preset.current_option_fn(self.device), "Air Fry")
        pending_before = dict(number._wfon_pending._DEFAULTS)
        with patch.object(number, "fryer_start_cook", new_callable=AsyncMock) as number_start, patch.object(
            select, "fryer_start_cook", new_callable=AsyncMock
        ) as select_start:
            for fn, value in ((self.temp.set_value_fn, 110), (self.duration.set_value_fn, 10), (self.preset.select_option_fn, "Roast")):
                with self.assertRaises(HomeAssistantError):
                    await fn(self.device, value)
            number_start.assert_not_awaited()
            select_start.assert_not_awaited()
        self.assertEqual(number._wfon_pending._PENDING.get(self.device.cid, pending_before), pending_before)

    async def test_fahrenheit_preserves_native_input(self):
        device = make_fryer("US", TemperatureUnits.FAHRENHEIT)
        entity = number.VeSyncNumberEntity(device, self.temp, Mock())
        self.assertEqual(entity.native_unit_of_measurement, "°F")
        self.assertEqual((entity.native_min_value, entity.native_max_value), (175, 400))
        await self.temp.set_value_fn(device, 350)
        self.assertEqual(entity.native_value, 350)
        device.state.cook_status = "cooking"
        device.state.cook_last_time = 30
        with patch.object(number, "fryer_start_cook", new_callable=AsyncMock, return_value=False) as start:
            self.assertFalse(await self.temp.set_value_fn(device, 356))
            start.assert_awaited_once_with(device, 180, 1, "Roast")
        self.assertEqual(number._wfon_pending.get(device, "temp_f"), 350)
