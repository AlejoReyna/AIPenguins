"""Holiday party handlers against the real Houdini listeners and converters."""
import inspect
import json
import os
import types
import unittest
from unittest import mock

import houdini.handlers
from houdini.handlers import XTListenerManager, XTPacket
from production.lab import holiday_party


class FakeRedis:
    def __init__(self):
        self.data = {}

    async def hget(self, key, field):
        value = self.data.get((key, field))
        return value.encode() if value is not None else None

    async def hset(self, key, field, value):
        self.data[key, field] = value


class FakePenguin:
    """Only what Houdini's Penguin really offers, so an invented method fails the test."""

    def __init__(self, server):
        self.id = 7
        self.server = server
        self.joined_world = True
        self.received_packets = set()
        self.sent = []

    async def send_xt(self, handler_id, *data):
        self.sent.append((handler_id, *data))


class HolidayPartyHoudiniTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        original = XTListenerManager.setup
        self.addCleanup(setattr, XTListenerManager, 'setup', original)
        self.server = types.SimpleNamespace(
            config=types.SimpleNamespace(type='world'), redis=FakeRedis())
        with mock.patch.dict(os.environ, {'LAB_SEASONAL_PARTY': 'holiday2412'}):
            self.assertTrue(holiday_party.install())
        self.manager = XTListenerManager(self.server)
        await self.manager.setup(houdini.handlers)
        self.penguin = FakePenguin(self.server)

    def party_listeners(self):
        return [listener for listeners in self.manager.values() for listener in listeners
                if listener.callback.__module__ == holiday_party.__name__]

    def listener(self, *packet):
        found = [item for item in self.manager[XTPacket(*packet)] if item in self.party_listeners()]
        self.assertEqual(len(found), 1)
        return found[0]

    async def test_joining_sends_features_cookie_and_party_dates(self):
        await self.listener('j', 'js')(self.penguin, [])
        self.assertEqual([packet[0] for packet in self.penguin.sent],
                         ['activefeatures', 'partycookie', 'partyservice'])
        self.assertEqual(json.loads(self.penguin.sent[1][1]), holiday_party.DEFAULT_PARTY_COOKIE)
        self.assertEqual(json.loads(self.penguin.sent[2][1])['partySettings']['numOfDaysInParty'], 30)

    async def test_packet_arguments_are_converted_and_saved(self):
        for packet, field in (('msgviewed', 'msgViewedArray'),
                              ('qcmsgviewed', 'communicatorMsgArray'),
                              ('qtaskcomplete', 'questTaskStatus')):
            with self.subTest(packet=packet):
                await self.listener('party', packet)(self.penguin, ['3'])
                name, cookie = self.penguin.sent[-1]
                self.assertEqual(name, 'partycookie')
                self.assertEqual(json.loads(cookie)[field][3], 1)

    async def test_every_handler_annotation_is_a_type(self):
        listeners = self.party_listeners()
        self.assertGreaterEqual(len(listeners), 14)
        for listener in listeners:
            for parameter in inspect.signature(listener.callback).parameters.values():
                self.assertNotIsInstance(parameter.annotation, str, listener.callback.__name__)


if __name__ == '__main__':
    unittest.main()
