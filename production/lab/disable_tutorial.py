"""Disable the Club Penguin new-player tutorial (intro_to_cp / NPE) on the world server.

Enabled by default; set ``LAB_DISABLE_TUTORIAL=false`` to restore Houdini's stock
new-player quest flow.

Hooks ``XTListenerManager.setup`` after Houdini finishes loading its built-in
handlers (same pattern as ``holiday_party.py``) and selectively overrides only the
handlers from ``houdini.handlers.play.experience`` via ``overrides=[...]`` so
``navigation.handle_join_server`` and room-join handlers stay intact.

Do not add ``from __future__ import annotations`` here: Houdini reads handler
annotations at runtime to convert packet arguments, and needs types, not strings.
"""
import json
import logging
import os
import types

logger = logging.getLogger('lab.disable_tutorial')

_FALSE_VALUES = frozenset({'0', 'false', 'no', 'off'})


def is_enabled() -> bool:
    raw = os.environ.get('LAB_DISABLE_TUTORIAL', 'true').strip().lower()
    return raw not in _FALSE_VALUES


def completed_quest_status(quest_settings_json: str) -> str:
    """Build an ``nxquestdata`` payload with every quest already claimed."""
    parsed = json.loads(quest_settings_json)
    quests = [
        {
            'id': quest['id'],
            'status': 'prize claimed',
            'tasks': [True for _ in quest.get('tasks', ())],
        }
        for quest in parsed.get('quests', ())
    ]
    return json.dumps({'quests': quests}, separators=(',', ':'))


def _build_handlers_module() -> types.ModuleType:
    from houdini import handlers
    from houdini.handlers import XTPacket
    from houdini.handlers.play import experience
    from houdini.handlers.play.navigation import handle_join_server

    mod = types.ModuleType('production.lab._disable_tutorial_handlers')

    async def _settings_and_status(p):
        quest_settings = p.server.cache.get(f'quest.settings.{p.room.id}')
        if quest_settings is None:
            quest_settings = await experience.get_quest_settings(p)
            p.server.cache.set(f'quest.settings.{p.room.id}', quest_settings)
        quest_status = p.server.cache.get(f'quest.disabled_status.{p.room.id}')
        if quest_status is None:
            quest_status = completed_quest_status(quest_settings)
            p.server.cache.set(f'quest.disabled_status.{p.room.id}', quest_status)
        return quest_settings, quest_status

    @handlers.handler(XTPacket('j', 'js'), pre_login=True, before=handle_join_server)
    async def handle_skip_tutorial_flags(p):
        p.opened_playercard = True
        p.special_wave = True
        p.special_dance = True
        p.special_snowball = True

    @handlers.handler(
        XTPacket('j', 'js'),
        after=handle_join_server,
        overrides=[experience.handle_quest_join_server],
    )
    @handlers.allow_once
    async def handle_quest_join_server_disabled(p):
        p.active_quests = []
        quest_settings, quest_status = await _settings_and_status(p)
        await p.send_xt('nxquestsettings', quest_settings)
        await p.send_xt('nxquestdata', quest_status)

    @handlers.handler(
        XTPacket('nx', 'nxquestactivate'),
        overrides=[experience.handle_quest_activate],
    )
    @handlers.allow_once
    async def handle_quest_activate_disabled(p):
        _, quest_status = await _settings_and_status(p)
        await p.send_xt('nxquestdata', quest_status)

    @handlers.handler(
        XTPacket('j', 'jr'),
        overrides=[experience.handle_quest_join_room],
    )
    async def handle_quest_join_room_disabled(p):
        return

    @handlers.handler(
        XTPacket('j', 'jp'),
        overrides=[experience.handle_quest_join_player_room],
    )
    async def handle_quest_join_player_room_disabled(p):
        return

    @handlers.handler(
        XTPacket('nx', 'gas'),
        overrides=[experience.handle_get_action_status],
    )
    @handlers.allow_once
    async def handle_get_action_status_disabled(p):
        await p.send_xt('gas', 1, 1, 1)

    for name, value in list(locals().items()):
        if name.startswith('handle_'):
            setattr(mod, name, value)
    return mod


def install() -> bool:
    """Register NPE-disabling handlers after Houdini loads built-in handlers."""
    if not is_enabled():
        return False
    from houdini.handlers import XTListenerManager

    original_setup = XTListenerManager.setup

    async def setup_without_tutorial(self, module, strict_load=None, exclude_load=None):
        await original_setup(self, module, strict_load=strict_load, exclude_load=exclude_load)
        if getattr(self.server.config, 'type', None) != 'world':
            return
        if getattr(self, '_lab_disable_tutorial_loaded', False):
            return
        self._lab_disable_tutorial_loaded = True
        tutorial_module = _build_handlers_module()
        await self.load(tutorial_module)
        logger.info('New-player tutorial (NPE) disabled on world server')

    XTListenerManager.setup = setup_without_tutorial
    return True
