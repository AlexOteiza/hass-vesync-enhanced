"""Offline regression tests for the EU preparation helper."""
import ast
import asyncio
from dataclasses import replace
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest

from pyvesync.const import AirFryerPresets, TemperatureUnits
from pyvesync.utils.helpers import Helpers

source = Path(__file__).parents[1] / 'custom_components/vesync/common.py'
tree = ast.parse(source.read_text(encoding='utf-8'))
nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
         and n.name in ('fryer_start_cook', 'device_temp_unit_name', 'requires_physical_start')]
class FakeDevice:
    device_region = 'EU'
    device_type = 'arbitrary-eu-model'
    temp_unit = TemperatureUnits.CELSIUS
    def _build_cook_request(self, recipe):
        return SimpleNamespace(to_dict=lambda: {'readyStart': False, 'startAct': {'cookTemp': recipe.target_temp}})
    async def call_bypassv2_api(self, **kwargs):
        self.request = kwargs
        return {'code': 0}

env = {'_dc_replace': replace, '_AirFryerPresets': AirFryerPresets,
       '_FRYER_PRESET_BY_NAME': {'Air Fry': AirFryerPresets.air_fry},
       'Helpers': Helpers, '_LOGGER': logging.getLogger(__name__),
       'VeSyncTurboBlazeFryer': FakeDevice, 'VeSyncBaseDevice': object}
exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), env)

class PreparationTests(unittest.TestCase):
    def test_eu_prepares_with_physical_confirmation(self):
        from unittest.mock import patch
        device = FakeDevice()
        with patch.object(Helpers, 'process_dev_response', return_value={'code': 0}):
            self.assertTrue(asyncio.run(env['fryer_start_cook'](device, 80, 1)))
        self.assertEqual(device.request['payload_method'], 'startCook')
        self.assertIs(device.request['data']['readyStart'], True)
        self.assertEqual(device.request['data']['startAct']['cookTemp'], 80)

    def test_region_detection(self):
        device = FakeDevice()
        self.assertTrue(env['requires_physical_start'](device))
        device.device_region = 'US'
        self.assertFalse(env['requires_physical_start'](device))
        self.assertFalse(env['requires_physical_start'](SimpleNamespace(device_region='EU')))
