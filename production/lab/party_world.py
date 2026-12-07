"""Dev-only ``/party`` command on the world server."""
import asyncio
import functools
import logging
import os
import time

from .party_bus import default_bus

logger = logging.getLogger('lab.party')

DISCO_ROOM = 120
DISCO_BOT_CAP = 6
GUEST_COUNT = 5
ACTIVE_STATUSES = ('requested', 'arriving', 'ready', 'dancing')
# A request the bots service has not picked up by then is abandoned (service down,
# LAB_PARTY_ENABLED missing on the bots container, or a crash mid-scene).
PICKUP_SECONDS = 20.0
WATCH_SECONDS = 90.0
FAILURE_MESSAGES = {
    'missing_guests': ('La fiesta no pudo empezar: faltan invitadas en el servicio de bots '
                       '(arranca los bots de trabajo con las cuentas fiesta*).'),
    'spawn': 'La fiesta no pudo empezar: las invitadas no lograron llegar a la disco.',
}
# Lowercase usernames of bots managed by this lab stack (work + optional party guests).
_DEFAULT_BOTS = frozenset({
    'baristaia', 'djia', 'pizzeroia',
    'fiestalila', 'fiestasol', 'fiestamar', 'fiestaverde', 'fiestaglam',
})


def _allowed_players():
    raw = os.environ.get('LAB_PARTY_PLAYERS', '').strip()
    if not raw:
        return None
    return frozenset(int(x) for x in raw.split(',') if x.strip().isdigit())


def _bot_usernames():
    raw = os.environ.get('LAB_PARTY_BOT_USERNAMES', '')
    extra = {x.strip().lower() for x in raw.split(',') if x.strip()}
    return _DEFAULT_BOTS | extra


class PartyBridge:
    """Authorizes ``/party``, enforces disco capacity, and publishes scene state."""

    def __init__(self, server, bus=None, clock=time.monotonic, wall=time.time,
                 pickup_seconds=PICKUP_SECONDS, watch_seconds=WATCH_SECONDS, poll_seconds=0.5):
        self.server = server
        self.bus = bus or default_bus(clock)
        self.clock = clock
        self.wall = wall
        self.pickup_seconds = pickup_seconds
        self.watch_seconds = watch_seconds
        self.poll_seconds = poll_seconds
        self._lock = asyncio.Lock()
        self._active = None  # scene_id str
        self._watcher = None

    def enabled(self):
        return os.environ.get('LAB_PARTY_ENABLED', '').lower() in ('1', 'true', 'yes')

    def _bots_in_room(self, room):
        usernames = _bot_usernames()
        return [p for p in room.penguins_by_id.values()
                if getattr(p, 'username', '').lower() in usernames]

    def _capacity_ok(self, room):
        bots = self._bots_in_room(room)
        # Five guests must be able to stand in the room with whoever is already there.
        needed = GUEST_COUNT
        return len(bots) + needed <= DISCO_BOT_CAP

    def _online(self, player_id):
        penguins = getattr(self.server, 'penguins_by_id', None)
        if penguins is None:
            return True  # unknown: do not guess the scene is stale
        return player_id in penguins

    def _stale_reason(self, document):
        """Why an active-looking scene no longer blocks a new one, or None."""
        status = document.get('status')
        if status not in ACTIVE_STATUSES:
            return None
        invoker = document.get('invoker_id')
        if invoker is not None and not self._online(int(invoker)):
            return 'invoker_offline'
        requested = document.get('requested_wall')
        if status == 'requested':
            if not isinstance(requested, (int, float)):
                return 'legacy_request'  # written before wall-clock stamps: never picked up
            if self.wall() - requested > self.pickup_seconds:
                return 'not_picked_up'
        return None

    async def try_chat(self, p, penguin_id, message):
        if not self.enabled():
            return False
        if penguin_id != p.id:
            return False
        normalized = message.strip()
        if normalized.casefold() != '/party':
            return False
        if getattr(p, 'username', '').lower() in _bot_usernames():
            return False
        if p.room is None or int(p.room.id) != DISCO_ROOM:
            await p.send_xt('mm', 'La fiesta solo funciona en la disco.', p.id)
            return True
        allowed = _allowed_players()
        if allowed is not None and p.id not in allowed:
            await p.send_xt('mm', 'No tienes permiso para invocar la fiesta.', p.id)
            return True
        if not self._capacity_ok(p.room):
            free = max(0, DISCO_BOT_CAP - len(self._bots_in_room(p.room)))
            await p.send_xt('mm',
                             f'No hay cupo en la pista ({free} plazas libres; se necesitan {GUEST_COUNT}).',
                             p.id)
            return True
        async with self._lock:
            existing = self.bus.read()
            if existing and existing.get('status') in ACTIVE_STATUSES:
                stale = self._stale_reason(existing)
                if stale is None:
                    await p.send_xt('mm', 'Ya hay una fiesta activa en la disco.', p.id)
                    return True
                logger.warning('party scene %s (%s) is stale: %s; replacing it',
                               existing.get('scene_id'), existing.get('status'), stale)
            scene_id = f'{int(self.clock())}:{p.id}'
            document = {
                'scene_id': scene_id,
                'status': 'requested',
                'invoker_id': p.id,
                'invoker_nick': p.nickname,
                'room_id': DISCO_ROOM,
                'x': int(p.x),
                'y': int(p.y),
                'requested_at': self.clock(),
                'requested_wall': self.wall(),
                'generation': int(existing.get('generation', 0)) + 1 if existing else 1,
            }
            self.bus.write(document)
            self._active = scene_id
        await p.send_xt('mm', '¡Invocaste a la fiesta! Las chicas están en camino.', p.id)
        logger.info('party requested by %s (%s) in room %s', p.nickname, p.id, DISCO_ROOM)
        self._watch(p, scene_id)
        return True

    def _watch(self, p, scene_id):
        if self._watcher is not None and not self._watcher.done():
            self._watcher.cancel()
        self._watcher = asyncio.ensure_future(self._follow(p, scene_id, self.wall()))

    async def _follow(self, p, scene_id, started):
        """Tell the invoker when the bots never answer or the scene fails to start."""
        try:
            while self.wall() - started < self.watch_seconds:
                await asyncio.sleep(self.poll_seconds)
                document = self.bus.read() or {}
                if document.get('scene_id') != scene_id:
                    return
                status = document.get('status')
                if status in ('ready', 'dancing', 'done', 'cancelled'):
                    return
                if status == 'failed':
                    reason = document.get('failed_reason') or 'error'
                    logger.warning('party scene %s failed: %s', scene_id, reason)
                    await self._notify(p, FAILURE_MESSAGES.get(
                        reason, f'La fiesta no pudo empezar ({reason}).'))
                    return
                if status == 'requested' and self.wall() - started > self.pickup_seconds:
                    logger.warning('party scene %s was not picked up by the bots service', scene_id)
                    await self._notify(p, 'El servicio de bots no respondió a /party. '
                                          '¿Está corriendo con LAB_PARTY_ENABLED?')
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('party watcher failed')

    async def _notify(self, p, text):
        if self._online(p.id):
            try:
                await p.send_xt('mm', text, p.id)
            except Exception:
                logger.debug('could not notify the party invoker')

    async def player_left(self, p):
        if not self.enabled():
            return
        document = self.bus.read()
        if not document or document.get('invoker_id') != p.id:
            return
        if document.get('status') in ('done', 'cancelled', 'failed'):
            return
        async with self._lock:
            document = self.bus.read()
            if not document or document.get('invoker_id') != p.id:
                return
            document['status'] = 'cancelled'
            document['cancel_reason'] = 'invoker_left'
            document['cancelled_at'] = self.clock()
            self.bus.write(document)
            self._active = None

    def update_document(self, patch):
        """Bots service merges progress (status, dance, etc.)."""
        async def _apply():
            async with self._lock:
                document = self.bus.read()
                if document is None:
                    return None
                document.update(patch)
                self.bus.write(document)
                return document
        return _apply()


def hook_chat_handler():
    """Route ``/party`` before Houdini's ``m#sm`` handler, whatever the image baked in.

    The image-time patch (``lab_party_houdini_patch.py``) only exists in runtime images
    built after /party landed; older images (such as ``runtime:lab-mobile``, which
    ``glaciar-dev.py`` prefers) broadcast ``/party`` as plain chat. Wrapping the
    listener's callback works with both: the image hook never sees ``/party`` because
    this wrapper answers it first, and every other message passes through unchanged.
    """
    from houdini.handlers.play import message as message_module

    listener = message_module.handle_send_message
    original = listener.callback
    if getattr(original, '_lab_party_hook', False):
        return

    @functools.wraps(original)
    async def handle_send_message(p, penguin_id: int, message: str):
        party = getattr(p.server, 'lab_party', None)
        if party is not None and not getattr(p, 'muted', False):
            if await party.try_chat(p, penguin_id, message):
                return
        return await original(p, penguin_id, message)

    handle_send_message._lab_party_hook = True
    listener.callback = handle_send_message


def install():
    """Hook message send and room removal when LAB_PARTY_ENABLED is set."""
    if os.environ.get('LAB_PARTY_ENABLED', '').lower() not in ('1', 'true', 'yes'):
        return
    from houdini.houdini import Houdini

    original_init = Houdini.__init__

    def initialize(self, config):
        original_init(self, config)
        if config.type == 'world':
            self.lab_party = PartyBridge(self)
            hook_chat_handler()

    Houdini.__init__ = initialize

    import houdini.data.room as room_mod

    _remove = room_mod.RoomMixin.remove_penguin

    async def remove_penguin(self, p):
        bridge = getattr(p.server, 'lab_party', None)
        if bridge is not None:
            await bridge.player_left(p)
        return await _remove(self, p)

    room_mod.RoomMixin.remove_penguin = remove_penguin