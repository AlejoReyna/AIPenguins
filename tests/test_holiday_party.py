import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from production.lab import holiday_party  # noqa: E402


class HolidayPartyTests(unittest.TestCase):
    def test_active_party_disabled_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(holiday_party.active_party())
            self.assertFalse(holiday_party.install())

    def test_active_party_ignores_unknown_names(self):
        with mock.patch.dict(os.environ, {'LAB_SEASONAL_PARTY': 'halloween9999'}, clear=True):
            self.assertIsNone(holiday_party.active_party())
            self.assertFalse(holiday_party.install())

    def test_active_party_accepts_holiday2412_and_defers_registration(self):
        class FakeHoudini:
            def __init__(self, config):
                self.config = config

        fake_houdini_mod = types.SimpleNamespace(Houdini=FakeHoudini)
        fake_pkg = types.SimpleNamespace(houdini=fake_houdini_mod)
        with mock.patch.dict(os.environ, {'LAB_SEASONAL_PARTY': 'holiday2412'}, clear=True), \
                mock.patch.dict(sys.modules, {'houdini': fake_pkg, 'houdini.houdini': fake_houdini_mod}), \
                mock.patch.object(holiday_party, '_register_handlers') as reg:
            self.assertEqual(holiday_party.active_party(), 'holiday2412')
            self.assertTrue(holiday_party.install())
            reg.assert_not_called()
            FakeHoudini(types.SimpleNamespace(type='login'))
            reg.assert_not_called()
            FakeHoudini(types.SimpleNamespace(type='world'))
            reg.assert_called_once_with('holiday2412')
            FakeHoudini(types.SimpleNamespace(type='world'))
            reg.assert_called_once_with('holiday2412')

    def test_cookie_handler_id_matches_holiday_2016_base(self):
        self.assertEqual(holiday_party.COOKIE_HANDLER_ID, 20161102)


if __name__ == '__main__':
    unittest.main()
