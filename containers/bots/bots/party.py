"""Dev disco party: five guests, circle dance, staggered affection emotes."""
import asyncio
import json
import logging
import math
import os
import time
from pathlib import Path

from . import actions, spacing
from .rooms import load_catalog

logger = logging.getLogger('bots.party')

DISCO_ROOM = 120
DANCE_FRAME = actions.BODY_ACTIONS['dance'][1]
GUEST_COUNT = 5

# ``u#se`` ids from the vanilla emote menu (heart, flower, music note).
EMOTE_HEART = 1
EMOTE_FLOWER = 3
EMOTE_MUSIC = 4
AFFECTION_EMOTES = (EMOTE_HEART, EMOTE_FLOWER, EMOTE_MUSIC)
EMOTE_VISIBLE_SECONDS = 5.5
EMOTE_GAP = (7.0, 13.0)
ACTIVE_STATUSES = ('requested', 'arriving', 'ready', 'dancing')
# Requests older than this (by wall clock) are left over from a previous run.
REQUEST_MAX_AGE = 30.0

RADIUS_X = 58
RADIUS_Y = 38

GUESTS = (
    {
        'username': 'fiestalila',
        'nickname': 'Lila',
        'lines': (
            'Save this dance for me?',
            'That pose has me looking your way.',
            "Don't keep me waiting on the floor.",
        ),
    },
    {
        'username': 'fiestasol',
        'nickname': 'Sol',
        'lines': (
            'You shine brighter than the disco ball.',
            'Those moves are winning me over.',
            'Come on, dance a little closer.',
        ),
    },
    {
        'username': 'fiestamar',
        'nickname': 'Mar',
        'lines': (
            'The rhythm looks great on you.',
            "Keep dancing like that and I won't let go.",
            'Do you always dance this well?',
        ),
    },
    {
        'username': 'fiestaverde',
        'nickname': 'Vera',
        'lines': (
            'This dance floor is ours tonight.',
            'I love how you move your feet.',
            "One more step and I'll follow you anywhere.",
        ),
    },
    {
        'username': 'fiestaglam',
        'nickname': 'Glam',
        'lines': (
            "You're the boss of this party.",
            "Stay in the middle, we've got you surrounded.",
            "Now that's how you start a party.",
        ),
    },
)


class PartySignal:
    """Polls the JSON bus the world server writes."""

    def __init__(self, path, clock, wall=time.time):
        self.path = Path(path)
        self.clock = clock
        self.wall = wall
        self._generation = 0

    def read(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def write(self, patch, scene_id=None):
        """Merge ``patch``; with ``scene_id``, only while that scene still owns the bus.

        A scene that ended (or was replaced by a newer ``/party``) must not overwrite
        the next scene's status with its own ``done``/``cancelled``.
        """
        document = self.read() or {}
        if scene_id is not None and document.get('scene_id') != scene_id:
            return False
        document.update(patch)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        payload = json.dumps(document, separators=(',', ':'), sort_keys=True)
        tmp.write_text(payload + '\n', encoding='utf-8')
        os.replace(tmp, self.path)
        return True

    def recover(self):
        """At startup: a scene a previous bots process left active can never finish."""
        document = self.read()
        if not document:
            return
        self._generation = int(document.get('generation', 0))
        status = document.get('status')
        if status == 'requested' and not self._expired(document):
            self._generation -= 1  # a fresh request made while we restarted: still serve it
        elif status in ACTIVE_STATUSES:
            logger.warning('party: dropping scene %s left %s by a previous run',
                           document.get('scene_id'), status)
            self.write({'status': 'cancelled', 'cancel_reason': 'bots_restart'})

    def _expired(self, document):
        requested = document.get('requested_wall')
        if not isinstance(requested, (int, float)):
            return True
        return self.wall() - requested > REQUEST_MAX_AGE

    def fresh_request(self):
        document = self.read()
        if not document:
            return None
        generation = int(document.get('generation', 0))
        if generation <= self._generation:
            return None
        if document.get('status') != 'requested':
            return None
        self._generation = generation
        if self._expired(document):
            logger.warning('party: ignoring stale request %s', document.get('scene_id'))
            self.write({'status': 'failed', 'failed_reason': 'stale'},
                       scene_id=document.get('scene_id'))
            return None
        return document


def circle_positions(center, rects, rng):
    """Five slots at 72° on a shallow ellipse (isometric floor)."""
    cx, cy = center
    slots = []
    offset = rng.uniform(0, 2 * math.pi)
    for index in range(GUEST_COUNT):
        angle = offset + index * (2 * math.pi / GUEST_COUNT)
        x = int(round(cx + RADIUS_X * math.cos(angle)))
        y = int(round(cy + RADIUS_Y * math.sin(angle)))
        if not any(rect.contains(x, y) for rect in rects):
            x = int(round(cx + (RADIUS_X - 12) * math.cos(angle)))
            y = int(round(cy + (RADIUS_Y - 8) * math.sin(angle)))
        slots.append((x, y))
    return slots


class PartyScene:
    """Runs one party lifecycle for a single invoker."""

    def __init__(self, manager, signal, document, clock, rng):
        self.manager = manager
        self.document = dict(document)
        self.clock = clock
        self.rng = rng
        self.signal = signal
        self.catalog = manager.config.catalog or load_catalog()
        self.room = self.catalog.rooms.get(DISCO_ROOM)
        self.tasks = []
        self._closed = False
        self._dancing = False
        self._invoker_dance_generation = 0
        self._processed_dance_gen = 0
        self._invoker_pos = (int(document['x']), int(document['y']))
        self._emote_turn = 0
        self._emote_task = None
        self._emote_visible_until = 0.0
        self._guest_sessions = []

    @property
    def scene_id(self):
        return self.document.get('scene_id')

    def _publish(self, patch):
        return self.signal.write(patch, scene_id=self.scene_id)

    @property
    def invoker_id(self):
        return int(self.document['invoker_id'])

    def guests(self):
        by_name = {s.bot.username.casefold(): s for s in self.manager.sessions}
        sessions = []
        for spec in GUESTS:
            session = by_name.get(spec['username'])
            if session is not None:
                sessions.append((spec, session))
        return sessions

    def missing_guests(self):
        online = {s.bot.username.casefold() for s in self.manager.sessions
                  if getattr(s, 'conn', None) is not None and s.player_id is not None}
        return [spec['username'] for spec in GUESTS if spec['username'] not in online]

    def snapshot_invoker(self):
        member = next((m for m in self.manager.world.members(DISCO_ROOM) if m.id == self.invoker_id), None)
        if member is None or member.x is None or member.y is None:
            return self._invoker_pos
        self._invoker_pos = (member.x, member.y)
        return self._invoker_pos

    async def run(self):
        try:
            self._publish({'status': 'arriving'})
            missing = self.missing_guests()
            if missing:
                logger.warning('party: guest sessions not configured or offline: %s '
                               '(run the work bots with scripts/prepare-party-guests.py)',
                               ', '.join(missing))
                await self._fail('missing_guests')
                return
            if not await self._spawn_guests():
                await self._fail('spawn')
                return
            await self._flirt_phase()
            self._publish({'status': 'ready'})
            await self._watch_invoker()
        except asyncio.CancelledError:
            raise
        finally:
            await self._cleanup()

    async def _spawn_guests(self):
        guests = self.guests()
        if len(guests) < GUEST_COUNT:
            return False
        invoker = self.snapshot_invoker()
        spawn_tasks = []
        for index, (spec, session) in enumerate(guests):
            spawn_tasks.append(self._bring_guest(session, spec, invoker, index))
        self._guest_sessions = [session for (_, session) in guests]
        results = await asyncio.gather(*spawn_tasks, return_exceptions=True)
        for (spec, _), result in zip(guests, results):
            if result is not True:
                logger.warning('party: guest %s could not join the disco: %r', spec['username'], result)
        return all(result is True for result in results)

    async def _bring_guest(self, session, spec, invoker, index):
        await self._pause_autonomy(session)
        if session.room_id != DISCO_ROOM:
            room = self.room
            spawn = room.walk_point(self.rng) if room else (330, 247)
            try:
                await session.change_room(DISCO_ROOM, spawn[0], spawn[1])
            except BaseException:
                return False
        floor = list(self.room.walk) if self.room else []
        origin = self._guest_xy(session)
        near = spacing.ring_spot(invoker, floor, [], self.rng, personal=50, origin=origin)
        target = near or spacing.pick_spot(floor, [], self.rng, personal=45, near=invoker, radius=90)
        if target is None:
            target = invoker
        await session.send_move(*target)
        await asyncio.sleep(min(4.0, math.hypot(target[0] - invoker[0], target[1] - invoker[1]) / 40 + 0.6))
        line = spec['lines'][index % len(spec['lines'])]
        await session.send_chat(session.player_id, line)
        return True

    def _guest_xy(self, session):
        member = next((m for m in self.manager.world.members(DISCO_ROOM)
                       if m.id == session.player_id), None)
        if member and member.x is not None:
            return (member.x, member.y)
        return self.room.spawn if self.room else (330, 247)

    async def _flirt_phase(self):
        guests = self.guests()
        for spec, session in guests:
            if self._closed:
                return
            await asyncio.sleep(self.rng.uniform(2.5, 4.5))
            await session.send_chat(session.player_id,
                                    self.rng.choice(spec['lines']))

    async def _watch_invoker(self):
        while not self._closed:
            if self.manager.world.human_room(self.invoker_id) != DISCO_ROOM:
                self._publish({'status': 'cancelled', 'cancel_reason': 'invoker_left'})
                return
            generation = self.manager.world.human_dance_generation(self.invoker_id)
            if generation > self._processed_dance_gen:
                self._processed_dance_gen = generation
                await self._form_and_dance()
            await asyncio.sleep(0.25)

    async def _form_and_dance(self):
        center = self.snapshot_invoker()
        rects = list(self.room.walk) if self.room else []
        positions = circle_positions(center, rects, self.rng)
        if not all(any(rect.contains(x, y) for rect in rects) for x, y in positions):
            glam = next((s for s in self._guest_sessions if s.bot.username == 'fiestaglam'), None)
            if glam is not None:
                await glam.send_chat(glam.player_id, 'Acércate un poco más al centro, guapo.')
        moves = []
        for session, spot in zip(self._guest_sessions, positions):
            moves.append(self._walk_and_dance(session, spot))
        await asyncio.gather(*moves)
        self._dancing = True
        self._publish({'status': 'dancing'})
        if self._emote_task is None or self._emote_task.done():
            self._emote_task = asyncio.create_task(self._emote_loop(), name='party-emotes')

    async def _walk_and_dance(self, session, spot):
        await session.send_move(spot[0], spot[1])
        await asyncio.sleep(min(3.5, math.hypot(spot[0] - self._invoker_pos[0],
                                                spot[1] - self._invoker_pos[1]) / 40 + 0.5))
        await session.send_frame(DANCE_FRAME)

    async def _emote_loop(self):
        turn = 0
        while self._dancing and not self._closed:
            if not self.manager.world.human_is_dancing(self.invoker_id):
                self._dancing = False
                return
            if self.manager.world.human_room(self.invoker_id) != DISCO_ROOM:
                return
            now = self.clock()
            if now < self._emote_visible_until:
                await asyncio.sleep(0.2)
                continue
            session = self._guest_sessions[turn % len(self._guest_sessions)]
            emote = AFFECTION_EMOTES[turn % len(AFFECTION_EMOTES)]
            await session.send_emote(emote)
            await session.send_frame(DANCE_FRAME)
            self._emote_visible_until = now + EMOTE_VISIBLE_SECONDS
            gap = self.rng.uniform(*EMOTE_GAP)
            await asyncio.sleep(gap)
            turn += 1

    async def _fail(self, reason):
        self._publish({'status': 'failed', 'failed_reason': reason})
        await self._cleanup(final=None)

    async def _cleanup(self, final='done'):
        if self._closed:
            return
        self._closed = True
        self._dancing = False
        if self._emote_task is not None:
            self._emote_task.cancel()
            await asyncio.gather(self._emote_task, return_exceptions=True)
        for session in self._guest_sessions:
            await self._resume_autonomy(session)
        if final is not None:
            document = self.signal.read() or {}
            if document.get('scene_id') == self.scene_id and document.get('status') in ACTIVE_STATUSES:
                self._publish({'status': final, 'ended_at': self.clock()})

    async def cancel(self):
        self._publish({'status': 'cancelled', 'cancel_reason': 'shutdown'})
        await self._cleanup(final=None)

    async def _pause_autonomy(self, session):
        if session.behavior.life is not None:
            await session.behavior.life.pause_party()
        session.behavior.party_hold = True

    async def _resume_autonomy(self, session):
        session.behavior.party_hold = False
        if session.behavior.life is not None:
            await session.behavior.life.resume_party()
        if session.room_id != session.bot.room and session.bot.room:
            if session.bot.spawn is not None:
                x, y = session.bot.spawn
            else:
                min_x, max_x, min_y, max_y = session.bot.area
                x = (min_x + max_x) // 2
                y = (min_y + max_y) // 2
            try:
                await session.change_room(session.bot.room, x, y)
            except BaseException:
                pass

    def on_invoker_move(self):
        if self._dancing:
            self._dancing = False
            if self._emote_task is not None:
                self._emote_task.cancel()
            self._emote_visible_until = 0.0

    def on_invoker_frame(self, frame):
        if frame == DANCE_FRAME:
            pass  # generation tracked on world model
        elif self._dancing:
            self.on_invoker_move()


class PartyCoordinator:
    """Single active scene per disco."""

    def __init__(self, manager, clock, rng):
        self.manager = manager
        self.clock = clock
        self.rng = rng
        path = os.environ.get('LAB_PARTY_BUS_PATH', '/var/lib/lab-party/scene.json')
        self.party_signal = PartySignal(path, clock)
        self._scene = None
        self._task = None
        self._poll = None

    def start(self):
        if os.environ.get('LAB_PARTY_ENABLED', '').lower() not in ('1', 'true', 'yes'):
            return
        self.party_signal.recover()
        logger.info('party: watching %s', self.party_signal.path)
        self._poll = asyncio.create_task(self._poll_loop(), name='party-poll')

    async def close(self):
        if self._poll is not None:
            self._poll.cancel()
            await asyncio.gather(self._poll, return_exceptions=True)
        if self._scene is not None:
            await self._scene.cancel()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _poll_loop(self):
        while True:
            document = self.party_signal.fresh_request()
            if document is not None:
                # The world server only replaces a scene it judged stale; follow it.
                if self._task is not None:
                    self._task.cancel()
                    await asyncio.gather(self._task, return_exceptions=True)
                logger.info('party: scene %s requested by %s', document.get('scene_id'),
                            document.get('invoker_id'))
                scene = PartyScene(self.manager, self.party_signal, document, self.clock, self.rng)
                self._scene = scene
                self._task = asyncio.create_task(self._run_scene(scene), name='party-scene')
            await asyncio.sleep(0.35)

    async def _run_scene(self, scene):
        try:
            await scene.run()
        except Exception:
            logger.exception('party: scene %s crashed', scene.scene_id)
            scene._publish({'status': 'failed', 'failed_reason': 'error'})
        finally:
            if self._scene is scene:
                self._scene = None
                self._task = None

    def on_human_move(self, player_id):
        scene = self._scene
        if scene is not None and player_id == scene.invoker_id:
            scene.on_invoker_move()

    def on_human_frame(self, player_id, frame):
        scene = self._scene
        if scene is not None and player_id == scene.invoker_id:
            scene.on_invoker_frame(frame)
