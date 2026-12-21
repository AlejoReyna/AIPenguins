import os
import sys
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

    def test_active_party_accepts_holiday2412(self):
        with mock.patch.dict(os.environ, {'LAB_SEASONAL_PARTY': 'holiday2412'}, clear=True):
            self.assertEqual(holiday_party.active_party(), 'holiday2412')
            with mock.patch.object(holiday_party, '_register_handlers') as reg:
                self.assertTrue(holiday_party.install())
                reg.assert_called_once_with('holiday2412')

    def test_cookie_handler_id_matches_holiday_2016_base(self):
        self.assertEqual(holiday_party.COOKIE_HANDLER_ID, 20161102)


if __name__ == '__main__':
    unittest.main()
