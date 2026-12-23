import asyncio
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from production.lab import disable_tutorial  # noqa: E402


class DisableTutorialTests(unittest.TestCase):
    def test_enabled_by_default_and_can_be_disabled_via_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(disable_tutorial.is_enabled())
        for off in ('0', 'false', 'FALSE', 'no', 'off'):
            with mock.patch.dict(os.environ, {'LAB_DISABLE_TUTORIAL': off}, clear=True):
                self.assertFalse(disable_tutorial.is_enabled())
                self.assertFalse(disable_tutorial.install())

    def test_completed_quest_status_marks_every_quest_and_task_claimed(self):
        settings = json.dumps({
            'ver': 1,
            'spawnRoomId': 100,
            'quests': [
                {'id': 1, 'name': 'shopping', 'awards': [], 'tasks': [{'type': 'room', 'data': 130}]},
                {'id': 2, 'name': 'puffle', 'awards': [], 'tasks': [{'type': 'room', 'data': 310}]},
                {'id': 3, 'name': 'igloo', 'awards': [], 'tasks': [{'type': '', 'data': None}]},
            ],
        })
        status = json.loads(disable_tutorial.completed_quest_status(settings))
        self.assertEqual(status, {
            'quests': [
                {'id': 1, 'status': 'prize claimed', 'tasks': [True]},
                {'id': 2, 'status': 'prize claimed', 'tasks': [True]},
                {'id': 3, 'status': 'prize claimed', 'tasks': [True]},
            ],
        })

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

        def fake_build():
            built.append('tutorial')
            return types.SimpleNamespace(__name__='fake_disable_tutorial')

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.dict(sys.modules, {'houdini': fake_pkg, 'houdini.handlers': fake_handlers_mod}), \
                mock.patch.object(disable_tutorial, '_build_handlers_module', side_effect=fake_build):
            self.assertTrue(disable_tutorial.install())
            self.assertEqual(built, [])

            login_mgr = FakeXTListenerManager('login')
            asyncio.run(login_mgr.setup('houdini.handlers'))
            self.assertEqual(built, [])

            world_mgr = FakeXTListenerManager('world')
            asyncio.run(world_mgr.setup('houdini.handlers'))
            self.assertEqual(built, ['tutorial'])
            self.assertEqual(loaded[-2][0], 'setup')
            self.assertEqual(loaded[-1][0], 'load')

            asyncio.run(world_mgr.setup('houdini.handlers'))
            self.assertEqual(built, ['tutorial'])

    def test_handlers_override_experience_and_send_completed_state(self):
        # Exercise _build_handlers_module with lightweight stub Houdini listener classes.
        registered = []

        class StubPacket:
            def __init__(self, *parts, ext='s'):
                self.id = ext + '%' + '#'.join(parts)

            def __eq__(self, other):
                return isinstance(other, StubPacket) and self.id == other.id

            def __hash__(self):
                return hash(self.id)

        class StubListener:
            def __init__(self, packet, fn, kwargs):
                self.packet = packet
                self.fn = fn
                self.kwargs = kwargs

            async def __call__(self, *args, **kwargs):
                return await self.fn(*args, **kwargs)

        def stub_handler(packet, **kwargs):
            def wrap(fn):
                listener = StubListener(packet, fn, kwargs)
                registered.append(listener)
                return listener
            return wrap

        fake_join = object()
        fake_exp = types.SimpleNamespace(
            handle_quest_join_server=object(),
            handle_quest_activate=object(),
            handle_quest_join_room=object(),
            handle_quest_join_player_room=object(),
            handle_get_action_status=object(),
            get_quest_settings=mock.AsyncMock(return_value=json.dumps({
                'ver': 1,
                'spawnRoomId': 100,
                'quests': [{'id': 1, 'name': 'shopping', 'awards': [], 'tasks': [{'type': 'room', 'data': 130}]}],
            })),
        )
        fake_handlers = types.SimpleNamespace(
            handler=stub_handler,
            allow_once=lambda fn: fn,
            XTPacket=StubPacket,
        )
        fake_nav = types.SimpleNamespace(handle_join_server=fake_join)
        fake_modules = {
            'houdini': types.SimpleNamespace(handlers=fake_handlers),
            'houdini.handlers': fake_handlers,
            'houdini.handlers.play': types.SimpleNamespace(experience=fake_exp, navigation=fake_nav),
            'houdini.handlers.play.experience': fake_exp,
            'houdini.handlers.play.navigation': fake_nav,
        }

        with mock.patch.dict(sys.modules, fake_modules):
            mod = disable_tutorial._build_handlers_module()

        self.assertEqual(mod.handle_skip_tutorial_flags.kwargs.get('pre_login'), True)
        self.assertIs(mod.handle_skip_tutorial_flags.kwargs.get('before'), fake_join)
        self.assertEqual(
            mod.handle_quest_join_server_disabled.kwargs.get('overrides'),
            [fake_exp.handle_quest_join_server],
        )
        self.assertEqual(
            mod.handle_quest_join_room_disabled.kwargs.get('overrides'),
            [fake_exp.handle_quest_join_room],
        )
        self.assertEqual(
            mod.handle_quest_join_player_room_disabled.kwargs.get('overrides'),
            [fake_exp.handle_quest_join_player_room],
        )
        self.assertEqual(
            mod.handle_quest_activate_disabled.kwargs.get('overrides'),
            [fake_exp.handle_quest_activate],
        )
        self.assertEqual(
            mod.handle_get_action_status_disabled.kwargs.get('overrides'),
            [fake_exp.handle_get_action_status],
        )

        cache_store = {}

        class FakeCache:
            def get(self, key):
                return cache_store.get(key)

            def set(self, key, value):
                cache_store[key] = value

        sent = []

        async def send_xt(*args):
            sent.append(args)

        penguin = types.SimpleNamespace(
            id=42,
            opened_playercard=False,
            special_wave=False,
            special_dance=False,
            special_snowball=False,
            active_quests=['stale'],
            room=types.SimpleNamespace(id=100),
            server=types.SimpleNamespace(cache=FakeCache()),
            send_xt=send_xt,
        )

        async def exercise():
            await mod.handle_skip_tutorial_flags(penguin)
            await mod.handle_quest_join_server_disabled(penguin)
            await mod.handle_quest_activate_disabled(penguin)
            await mod.handle_quest_join_room_disabled(penguin)
            await mod.handle_quest_join_player_room_disabled(penguin)
            await mod.handle_get_action_status_disabled(penguin)

        asyncio.run(exercise())

        self.assertTrue(penguin.opened_playercard)
        self.assertTrue(penguin.special_wave)
        self.assertTrue(penguin.special_dance)
        self.assertTrue(penguin.special_snowball)
        self.assertEqual(penguin.active_quests, [])
        self.assertEqual(sent[0][0], 'nxquestsettings')
        self.assertEqual(sent[1][0], 'nxquestdata')
        self.assertEqual(json.loads(sent[1][1]), {'quests': [{'id': 1, 'status': 'prize claimed', 'tasks': [True]}]})
        self.assertEqual(sent[2], sent[1])
        self.assertEqual(sent[3], ('gas', 1, 1, 1))
        fake_exp.get_quest_settings.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
