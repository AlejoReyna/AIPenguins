"""Chat screening: what is stopped, what is allowed, and that only flags are stored."""
import asyncio
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from production.lab import moderation as m  # noqa: E402

_spec = importlib.util.spec_from_file_location('lab_signup_limit', ROOT / 'containers/runtime/lab_signup_limit.py')
limit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(limit)


class ClassifyTest(unittest.TestCase):
    def assertCategory(self, text, category):
        self.assertEqual(m.classify(text), category, text)

    def test_child_sexual_content(self):
        for text in ('quiero ver niñas desnudas', 'tengo 12 años y quiero sexo', 'pásame packs de menores',
                     'soy pedófilo', 'P0rn0 infantil', 'n1ñas s3xy', 'tengo 11años mandame nudes',
                     'kids naked', 'p e d o f i l o'):
            self.assertCategory(text, m.CHILD)

    def test_rape(self):
        for text in ('te voy a violar', 'la violaron', 'VIOLAAAR', 'i will rape you', 'v i o l a r'):
            self.assertCategory(text, m.RAPE)

    def test_sexual_abuse(self):
        for text in ('mandame tu pack', 'pasame nudes', 'enséñame fotos desnuda', 'acoso sexual',
                     'send me nudes'):
            self.assertCategory(text, m.SEXUAL_ABUSE)

    def test_illegal(self):
        for text in ('vendo coca barata', 'se vende cristal', 'compro armas', 'tarjetas clonadas a 100',
                     'te voy a doxxear', 'hackear cuentas de facebook'):
            self.assertCategory(text, m.ILLEGAL)

    def test_swearing_and_everyday_chat_pass(self):
        for text in ('a la verga wey', 'me vale madre', 'pinche niño culero', 'no mames qué pedo',
                     'chinga tu madre', 'hola, cómo estás', 'violaste las reglas del juego',
                     'eso viola la privacidad', 'tengo 12 años', 'la niña tiene un puffle rosa',
                     'el violín suena bien', 'me gusta el color violeta', 'tengo coca cola',
                     'qué pack de ropa compraste', 'vamos al rapero show', 'el niño ganó el sled race'):
            self.assertIsNone(m.classify(text), text)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class ScreenTest(unittest.TestCase):
    def test_split_message_is_caught_with_its_evidence(self):
        screen = m.Screen(clock=Clock())
        self.assertEqual(screen.check(1, 'oye'), (None, ()))
        self.assertEqual(screen.check(1, 'quiero ver niñas'), (None, ()))
        category, evidence = screen.check(1, 'desnudas')
        self.assertEqual(category, m.CHILD)
        self.assertEqual(evidence, ('oye', 'quiero ver niñas', 'desnudas'))

    def test_window_expires_and_players_are_separate(self):
        clock = Clock()
        screen = m.Screen(clock=clock)
        screen.check(1, 'niñas')
        self.assertEqual(screen.check(2, 'desnudas'), (None, ()))
        clock.t = m.WINDOW_SECONDS + 1
        self.assertEqual(screen.check(1, 'desnudas'), (None, ()))


class FakeDb:
    def __init__(self):
        self.statements = []

    def text(self, sql):

        class Clause:
            def __init__(self, params=None):
                self.sql, self.params = sql, params or {}

            def bindparams(self, **params):
                return Clause(params)
        return Clause()

    async def status(self, clause):
        self.statements.append((clause.sql, clause.params))


class BridgeTest(unittest.TestCase):
    def _player(self):
        room = SimpleNamespace(id=100, send_xt=mock.AsyncMock())
        return SimpleNamespace(id=7, username='pinguino', room=room, muted=False)

    def test_clean_lines_store_nothing(self):
        db = FakeDb()
        bridge = m.ModerationBridge(m.FlagStore(db))
        p = self._player()
        self.assertFalse(asyncio.run(bridge.screen_chat(p, 'hola a todos')))
        self.assertEqual(db.statements, [])
        p.room.send_xt.assert_not_called()

    def test_flagged_line_is_stopped_stored_and_mutes_on_repeat(self):
        db = FakeDb()
        bridge = m.ModerationBridge(m.FlagStore(db, retention_days=90))
        p = self._player()
        self.assertTrue(asyncio.run(bridge.screen_chat(p, 'te voy a violar')))
        inserts = [params for sql, params in db.statements if sql.startswith('INSERT')]
        self.assertEqual(inserts, [{'penguin_id': 7, 'username': 'pinguino', 'room_id': 100,
                                    'category': m.RAPE, 'message': 'te voy a violar'}])
        self.assertTrue(any(sql.startswith('CREATE TABLE IF NOT EXISTS') for sql, _ in db.statements))
        self.assertTrue(any(sql.startswith('DELETE') for sql, _ in db.statements))
        self.assertEqual(p.room.send_xt.await_args.args[0], 'mm')
        asyncio.run(bridge.screen_chat(p, 'vendo coca'))
        self.assertFalse(p.muted)
        asyncio.run(bridge.screen_chat(p, 'mandame tu pack'))
        self.assertTrue(p.muted)

    def test_store_failure_still_stops_the_line(self):
        class Broken:
            async def add(self, *args):
                raise RuntimeError('db down')
        p = self._player()
        self.assertTrue(asyncio.run(m.ModerationBridge(Broken()).screen_chat(p, 'te voy a violar')))


class FakeRedis:
    def __init__(self):
        self.data, self.ttl = {}, {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key], self.ttl[key] = str(value).encode(), ex
        return True

    async def incr(self, key):
        self.data[key] = str(int(self.data.get(key, b'0')) + 1).encode()
        return int(self.data[key])


def _request(header='', ip='10.42.0.5'):
    return SimpleNamespace(headers={'x-lab-client-ip': header} if header else {}, ip=ip)


class SignupLimitTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {'LAB_SIGNUP_IP_SECRET': 'k'}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ('LAB_SIGNUP_MAX_PER_IP', 'LAB_SIGNUP_IP_WINDOW_HOURS'):
            os.environ.pop(name, None)

    def test_one_signup_per_connection_per_day(self):
        redis = FakeRedis()
        key = asyncio.run(limit.check(redis, _request('8.8.8.8')))
        self.assertTrue(key.startswith(limit.KEY_PREFIX))
        self.assertNotIn('8.8.8.8', key)
        asyncio.run(limit.record(redis, key))
        self.assertEqual(redis.ttl[key], 24 * 3600)
        self.assertIs(asyncio.run(limit.check(redis, _request('8.8.8.8'))), False)
        self.assertTrue(asyncio.run(limit.check(redis, _request('1.1.1.1'))))

    def test_ipv6_is_bucketed_by_64(self):
        self.assertEqual(limit.bucket('2606:4700:1:2:aaaa::1'), limit.bucket('2606:4700:1:2:bbbb::9'))
        self.assertNotEqual(limit.bucket('2606:4700:1:2::1'), limit.bucket('2606:4700:1:3::1'))
        self.assertEqual(limit.bucket('::ffff:8.8.8.8'), '8.8.8.8')
        self.assertIsNone(limit.bucket('not-an-ip'))

    def test_lan_cluster_and_loopback_are_not_limited(self):
        for address in ('192.168.0.10', '10.42.0.5', '127.0.0.1', '::1', 'fe80::1', '::ffff:10.0.0.1'):
            self.assertIsNone(limit.bucket(address), address)
        redis = FakeRedis()
        self.assertIsNone(asyncio.run(limit.check(redis, _request('', ip='10.42.0.5'))))

    def test_limit_can_be_raised_or_disabled(self):
        redis = FakeRedis()
        with mock.patch.dict(os.environ, {'LAB_SIGNUP_MAX_PER_IP': '2'}):
            key = asyncio.run(limit.check(redis, _request('8.8.8.8')))
            asyncio.run(limit.record(redis, key))
            self.assertTrue(asyncio.run(limit.check(redis, _request('8.8.8.8'))))
        with mock.patch.dict(os.environ, {'LAB_SIGNUP_MAX_PER_IP': '0'}):
            self.assertIsNone(asyncio.run(limit.check(redis, _request('8.8.8.8'))))

    def test_redis_failure_lets_signup_through(self):
        class Down:
            async def get(self, key):
                raise ConnectionError
        self.assertIsNone(asyncio.run(limit.check(Down(), _request('8.8.8.8'))))


if __name__ == '__main__':
    unittest.main()
