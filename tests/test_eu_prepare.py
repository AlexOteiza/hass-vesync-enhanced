"""Offline regression tests for European air-fryer preparation."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from pyvesync.const import TemperatureUnits
from pyvesync.devices.vesynckitchen import VeSyncTurboBlazeFryer

# common.py has no Home Assistant dependencies. Load it directly so the
# tests can run with only the integration's pyvesync dependency installed.
spec = importlib.util.spec_from_file_location(
    "vesync_common", Path(__file__).parents[1] / "custom_components/vesync/common.py"
)
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)


def make_fryer(region="EU", unit=TemperatureUnits.CELSIUS):
    device = Mock(spec=VeSyncTurboBlazeFryer)
    device.device_region = region
    device.temp_unit = unit
    device.device_name = "Test fryer"
    device.device_type = "test-model"
    device.manager = SimpleNamespace(account_id="test-account")
    device.state = Mock(cook_status="standby")
    device.last_response = None
    device.min_temp_c, device.max_temp_c = 80, 205
    device.min_temp_f, device.max_temp_f = 175, 400
    device.update = AsyncMock(side_effect=lambda: set_status(device, "standby"))
    device.end = AsyncMock(return_value=True)
    device._build_cook_request.side_effect = lambda recipe: (
        VeSyncTurboBlazeFryer._build_cook_request(device, recipe)
    )
    device.call_bypassv2_api = AsyncMock(return_value={"code": 0})
    device.set_mode_from_recipe = AsyncMock(return_value=True)
    return device


def set_status(device, status):
    device.last_response = SimpleNamespace(response_data={
        "code": 0, "result": {"code": 0, "result": {"cookStatus": status}}
    })
    device.state.cook_status = "cookStop" if status == "ready" else status


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_eu_prepares_with_physical_confirmation(self):
        device = make_fryer()
        statuses = iter(("standby", "ready", "ready"))
        device.update.side_effect = lambda: set_status(device, next(statuses))
        self.assertTrue(await common.fryer_start_cook(device, 80, 1))
        request = device.call_bypassv2_api.await_args.kwargs
        self.assertEqual(request["payload_method"], "startCook")
        self.assertIs(request["data"]["readyStart"], True)
        self.assertEqual(request["data"]["tempUnit"], "c")
        self.assertEqual(request["data"]["startAct"]["cookTemp"], 80)
        self.assertEqual(request["data"]["startAct"]["cookSetTime"], 60)
        device.set_mode_from_recipe.assert_not_awaited()
        self.assertEqual(common.fryer_cook_status(device), "ready")
        self.assertTrue(await common.fryer_start_cook(device, 80, 1))
        device.call_bypassv2_api.assert_awaited_once()

    async def test_eu_rejection_is_reported(self):
        device = make_fryer()
        device.call_bypassv2_api.return_value = {
            "code": 0, "result": {"code": 11000000}
        }
        self.assertFalse(await common.fryer_start_cook(device, 80, 1))
        self.assertEqual(device.last_response.code, 11000000)
        device.set_mode_from_recipe.assert_not_awaited()

    async def test_unknown_api_code_is_preserved(self):
        device = make_fryer()
        device.call_bypassv2_api.return_value = {
            "code": 0, "result": {"code": 987654321}
        }
        self.assertFalse(await common.fryer_start_cook(device, 100, 1))
        self.assertEqual(device.last_response.code, 987654321)
        self.assertIn("987654321", device.last_response.message)

    async def test_eu_start_is_idempotent_when_ready_or_running(self):
        for status in ("ready", "cooking", "heating"):
            with self.subTest(status=status):
                device = make_fryer()
                device.update.side_effect = lambda: set_status(device, status)
                self.assertTrue(await common.fryer_start_cook(device, 100, 1))
                device.call_bypassv2_api.assert_not_awaited()

    async def test_eu_paused_program_requires_cancellation(self):
        device = make_fryer()
        device.update.side_effect = lambda: set_status(device, "pullOut")
        self.assertFalse(await common.fryer_start_cook(device, 100, 1))
        self.assertIn("Cancel", device.last_response.message)
        self.assertTrue(common.fryer_session_active(device))
        device.call_bypassv2_api.assert_not_awaited()

    async def test_eu_rejects_out_of_range_temperature_locally(self):
        device = make_fryer()
        for temperature in (70, 232):
            with self.subTest(temperature=temperature):
                self.assertFalse(await common.fryer_start_cook(device, temperature, 1))
        device.call_bypassv2_api.assert_not_awaited()

    async def test_eu_does_not_prepare_without_confirmed_status(self):
        device = make_fryer()
        device.update.side_effect = lambda: None
        self.assertFalse(await common.fryer_start_cook(device, 100, 1))
        device.call_bypassv2_api.assert_not_awaited()

    async def test_eu_cancel_is_idempotent_in_standby(self):
        device = make_fryer()
        self.assertTrue(await common.fryer_end_cook(device))
        device.end.assert_not_awaited()
        device.update.side_effect = lambda: set_status(device, "ready")
        self.assertTrue(await common.fryer_end_cook(device))
        device.end.assert_awaited_once()

    async def test_us_preserves_native_start(self):
        device = make_fryer("US", TemperatureUnits.FAHRENHEIT)
        self.assertTrue(await common.fryer_start_cook(device, 80, 1))
        recipe = device.set_mode_from_recipe.await_args.args[0]
        self.assertEqual(recipe.target_temp, 176)
        self.assertEqual(recipe.temp_unit, "f")
        self.assertEqual(recipe.cook_time, 60)
        device.call_bypassv2_api.assert_not_awaited()

    def test_region_detection_uses_device_metadata(self):
        self.assertTrue(common.requires_physical_start(make_fryer("eu")))
        self.assertFalse(common.requires_physical_start(make_fryer("US")))
        self.assertFalse(common.requires_physical_start(make_fryer(None)))
        self.assertFalse(common.requires_physical_start(SimpleNamespace(device_region="EU")))

    def test_ready_status_uses_existing_poll_response(self):
        device = make_fryer()
        device.state.cook_status = "cookStop"
        device.last_response = SimpleNamespace(response_data={
            "code": 0, "result": {"code": 0, "result": {"cookStatus": "ready"}}
        })
        self.assertEqual(common.fryer_cook_status(device), "ready")
        device.state.cook_status = "cooking"
        self.assertEqual(common.fryer_cook_status(device), "cooking")
        device.state.cook_status = "cookStop"
        device.last_response.response_data["result"]["result"]["cookStatus"] = "cookStop"
        self.assertEqual(common.fryer_cook_status(device), "cookStop")
        device.last_response = None
        self.assertEqual(common.fryer_cook_status(device), "cookStop")
        device.call_bypassv2_api.assert_not_awaited()

    def test_temperature_conversion(self):
        self.assertEqual(common.device_temp_as_c(make_fryer(unit="f"), 176), 80)
        self.assertEqual(common.device_temp_as_f(make_fryer(unit="c"), 80), 176)
