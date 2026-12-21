"""Seasonal Holiday Party (2016/2412 base) handlers for the Houdini world server.

Enabled when ``LAB_SEASONAL_PARTY`` is set (e.g. ``holiday2412``). Hooks
``Houdini.start`` and loads the party's XT listeners via
``self.xt_listeners.load(...)`` **after** Houdini finishes its own
``xt_listeners.setup(...)``, avoiding circular imports between
``houdini.handlers.play.navigation`` and ``houdini.handlers.games``.

Do not add ``from __future__ import annotations`` here: Houdini reads handler
annotations at runtime to convert packet arguments, and needs types, not strings.
"""
import logging
import os
import types
from typing import Optional

logger = logging.getLogger('lab.holiday_party')

SUPPORTED_PARTIES = frozenset({'holiday2412', 'holiday2016'})
COOKIE_HANDLER_ID = 20161102
PARTY_CACHE_PREFIX = 'seasonal_party:'

DEFAULT_PARTY_COOKIE = {
    'msgViewedArray': [0] * 10,
    'communicatorMsgArray': [0] * 10,
    'questTaskStatus': [0] * 10,
}

# Optional reward item awarded after donating to Coins For Change; skipped if
# the ID is not present in the server's item table.
CFC_REWARD_ITEM_ID = 90907
CFC_STAMPS = (
    (1, 191),
    (5000, 294),
    (10000, 296),
)


def active_party() -> Optional[str]:
    name = os.environ.get('LAB_SEASONAL_PARTY', '').strip().lower()
    if name in SUPPORTED_PARTIES:
        return name
    return None


def _cache_key(party_name: str) -> str:
    return f'{PARTY_CACHE_PREFIX}{party_name}'


def _build_handlers_module(party_name: str) -> types.ModuleType:
    import ujson

    from houdini import handlers
    from houdini.data import db
    from houdini.data.igloo import Flooring, Furniture, Igloo, Location
    from houdini.data.item import Item
    from houdini.data.penguin import CfcDonation
    from houdini.handlers import Priority, XTPacket
    from houdini.handlers.play.navigation import handle_join_server

    cache_key = _cache_key(party_name)
    mod = types.ModuleType('production.lab._holiday_party_handlers')

    async def _load_cookie(p):
        raw = await p.server.redis.hget(cache_key, p.id)
        if raw is None:
            encoded = ujson.dumps(DEFAULT_PARTY_COOKIE)
            await p.server.redis.hset(cache_key, p.id, encoded)
            return dict(DEFAULT_PARTY_COOKIE), encoded
        encoded = raw.decode('utf-8') if isinstance(raw, (bytes, bytearray)) else raw
        return ujson.loads(encoded), encoded

    async def _save_flag(p, field: str, index: int):
        cookie, _ = await _load_cookie(p)
        values = cookie.setdefault(field, [0] * 10)
        if 0 <= index < len(values):
            values[index] = 1
        encoded = ujson.dumps(cookie)
        await p.server.redis.hset(cache_key, p.id, encoded)
        await p.send_xt('partycookie', encoded)

    @handlers.handler(XTPacket('party', 'transform'))
    async def handle_party_transformation(p, transform_id: int):
        p.avatar = transform_id
        await p.room.send_xt('spts', p.id, transform_id)

    @handlers.handler(XTPacket('party', 'partycookie'), priority=Priority.Override)
    async def handle_party_cookie(p):
        _, encoded = await _load_cookie(p)
        await p.send_xt('partycookie', encoded)

    @handlers.handler(XTPacket('party', 'msgviewed'), priority=Priority.Override)
    async def handle_party_message_viewed(p, message_index: int):
        await _save_flag(p, 'msgViewedArray', message_index)

    @handlers.handler(XTPacket('party', 'qcmsgviewed'), priority=Priority.Override)
    async def handle_party_communicator_message_viewed(p, message_index: int):
        await _save_flag(p, 'communicatorMsgArray', message_index)

    @handlers.handler(XTPacket('party', 'qtaskcomplete'), priority=Priority.Override)
    async def handle_party_task_complete(p, task_index: int):
        await _save_flag(p, 'questTaskStatus', task_index)

    @handlers.handler(XTPacket('party', 'qtupdate'), priority=Priority.Override)
    @handlers.cooldown(5)
    async def handle_party_coins_award(p, coins: int):
        await p.update(coins=p.coins + 5).apply()
        await p.send_xt('dc', p.coins)

    @handlers.handler(XTPacket('party', 'cfcglobaltotal'))
    async def handle_party_cfc_total(p, index: int = 0):
        total = await db.select([db.func.sum(CfcDonation.coins)]).gino.scalar()
        await p.send_xt('cfcglobaltotal', total or 0)

    @handlers.handler(XTPacket('party', 'cfcstationdonate'))
    async def handle_party_cfc_donate(p, coins: int):
        if p.coins < coins or not (100 <= coins <= 10000):
            return
        await p.update(coins=p.coins - coins).apply()
        await CfcDonation.create(penguin_id=p.id, coins=coins, charity=1)
        await p.send_xt('dc', p.coins)
        donated = await db.select([db.func.sum(CfcDonation.coins)]).where(
            CfcDonation.penguin_id == p.id
        ).gino.scalar() or 0
        for threshold, stamp_id in CFC_STAMPS:
            if donated >= threshold and stamp_id in p.server.stamps:
                await p.add_stamp(p.server.stamps[stamp_id])
        if donated > 0 and CFC_REWARD_ITEM_ID in p.server.items:
            await p.add_inventory(p.server.items[CFC_REWARD_ITEM_ID], cost=0)

    @handlers.handler(XTPacket('i', 'ai'))
    async def handle_cfc_item(p, item: Item):
        if item is not None and p.coins >= item.cost and item.cost > 0:
            await CfcDonation.create(penguin_id=p.id, coins=item.cost, charity=1)

    @handlers.handler(XTPacket('g', 'ag'))
    async def handle_cfc_flooring(p, flooring: Flooring):
        if flooring is not None and p.coins >= flooring.cost and flooring.cost > 0:
            await CfcDonation.create(penguin_id=p.id, coins=flooring.cost, charity=1)

    @handlers.handler(XTPacket('g', 'aloc'))
    async def handle_cfc_location(p, location: Location):
        if location is not None and p.coins >= location.cost and location.cost > 0:
            await CfcDonation.create(penguin_id=p.id, coins=location.cost, charity=1)

    @handlers.handler(XTPacket('g', 'au'))
    async def handle_cfc_igloo(p, igloo: Igloo):
        if igloo is not None and p.coins >= igloo.cost and igloo.cost > 0:
            await CfcDonation.create(penguin_id=p.id, coins=igloo.cost, charity=1)

    @handlers.handler(XTPacket('g', 'af'))
    async def handle_cfc_furniture(p, furniture: Furniture):
        if furniture is not None and p.coins >= furniture.cost and furniture.cost > 0:
            await CfcDonation.create(penguin_id=p.id, coins=furniture.cost, charity=1)

    @handlers.handler(XTPacket('j', 'js'), after=handle_join_server)
    @handlers.allow_once
    async def handle_get_partysettings(p):
        await p.send_xt('activefeatures', COOKIE_HANDLER_ID)
        _, encoded = await _load_cookie(p)
        await p.send_xt('partycookie', encoded)
        await p.send_xt(
            'partyservice',
            '{"partySettings":{"unlockDayIndex":30,"numOfDaysInParty":30},'
            '"partyStartDate":"2026-12-01 00:00:00",'
            '"partyEndDate":"2027-01-06 00:00:00"}',
        )

    for name, value in list(locals().items()):
        if name.startswith('handle_'):
            setattr(mod, name, value)
    return mod


def install() -> bool:
    """Register seasonal holiday party handlers after Houdini loads built-in handlers."""
    party_name = active_party()
    if party_name is None:
        return False
    from houdini.handlers import XTListenerManager

    original_setup = XTListenerManager.setup

    async def setup_with_holiday_party(self, module, strict_load=None, exclude_load=None):
        await original_setup(self, module, strict_load=strict_load, exclude_load=exclude_load)
        if getattr(self.server.config, 'type', None) != 'world':
            return
        if getattr(self, '_lab_holiday_party_loaded', False):
            return
        self._lab_holiday_party_loaded = True
        party_module = _build_handlers_module(party_name)
        await self.load(party_module)
        logger.info('Seasonal holiday party enabled: %s (cookie %s)', party_name, COOKIE_HANDLER_ID)

    XTListenerManager.setup = setup_with_holiday_party
    return True
