import asyncio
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

    def test_install_hooks_xt_listener_setup_and_loads_once_for_world(self):
        loaded = []
        built = []

        class FakeXTListenerManager:
            def __init__(self, server_type):
                self.server = types.SimpleNamespace(config=types.SimpleNamespace(type=server_type))

            async def setup(self, module, strict_load=None, exclude_load=None):
                loaded.append(('setup', self.server.config.type, module))

            async def load(self, module):
                loaded.append(('load', self.server.config.type, module))

        fake_handlers_mod = types.SimpleNamespace(XTListenerManager=FakeXTListenerManager)
        fake_pkg = types.SimpleNamespace(handlers=fake_handlers_mod)

        def fake_build(name):
            built.append(name)
            return types.SimpleNamespace(__name__=f'fake_{name}')

        with mock.patch.dict(os.environ, {'LAB_SEASONAL_PARTY': 'holiday2412'}, clear=True), \
                mock.patch.dict(sys.modules, {'houdini': fake_pkg, 'houdini.handlers': fake_handlers_mod}), \
                mock.patch.object(holiday_party, '_build_handlers_module', side_effect=fake_build):
            self.assertTrue(holiday_party.install())
            self.assertEqual(built, [])

            login_mgr = FakeXTListenerManager('login')
            asyncio.run(login_mgr.setup('houdini.handlers'))
            self.assertEqual(built, [])

            world_mgr = FakeXTListenerManager('world')
            asyncio.run(world_mgr.setup('houdini.handlers'))
            self.assertEqual(built, ['holiday2412'])
            self.assertEqual(loaded[-2][0], 'setup')
            self.assertEqual(loaded[-1][0], 'load')

            # Calling setup again on the same manager does not double-load.
            asyncio.run(world_mgr.setup('houdini.handlers'))
            self.assertEqual(built, ['holiday2412'])

    def test_cookie_handler_id_matches_holiday_2016_base(self):
        self.assertEqual(holiday_party.COOKIE_HANDLER_ID, 20161102)


if __name__ == '__main__':
    unittest.main()
