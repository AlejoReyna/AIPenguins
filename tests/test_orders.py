"""Pizza Parlor orders: the waitress takes an unnamed order instead of leaving it to chance."""
import asyncio
import json
from types import SimpleNamespace
import unittest

from bots.orders import ORDER_INSTRUCTION, is_waiter, places_order, takes_orders

from test_brain import FakeVoice, fixture
from test_world import record

# Production odds for unnamed chat; other_chance=0 makes "answered by luck" impossible.
STRICT = dict(hello_chance=0, question_chance=0, other_chance=0, group_chance=0, chime_chance=0)


class OrderIntentTests(unittest.TestCase):
    def test_orders_and_small_talk(self):
        for line in ('quiero una pizza de pepperoni', 'me das una pizza hawaiana por favor',
                     'una de queso y un refresco', 'quisiera ordenar', 'me traes un refresco',
                     'dame un café', 'me puedes tomar la orden?', 'Can I get a slice please',
                     'quiero la especial'):
            self.assertTrue(places_order(line), line)
        for line in ('quiero bailar', 'me gusta la pizza', 'hola', 'quiero ir al dojo',
                     'la pizza de aquí es rara', 'dónde está la pizzería', 'me das tu número',
                     'una pregunta', 'dos amigos vienen', '', None):
            self.assertFalse(places_order(line), line)

    def test_who_serves(self):
        manager = fixture(usernames=('peperina', 'lolaritmo'))
        self.addCleanup(lambda: asyncio.run(manager.close()))
        peperina, lola = (s.bot for s in manager.sessions)
        self.assertTrue(takes_orders(peperina) and is_waiter(peperina))
        self.assertFalse(takes_orders(lola))
        cook = SimpleNamespace(card=None, personality='Pizzero amable: representa pedidos y entregas.')
        self.assertTrue(takes_orders(cook))
        self.assertFalse(is_waiter(cook))


class OrderRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def make(self, usernames=('peperina',), provider=None):
        manager = fixture(usernames=usernames, provider=provider or FakeVoice(), **STRICT)
        self.addAsyncCleanup(manager.close)
        return manager, manager.director

    async def test_unnamed_order_always_reaches_the_waitress(self):
        manager, director = await self.make()
        self.assertEqual(manager.sessions[0].room_id, 330)
        for _ in range(50):
            self.assertEqual([s.bot.username for s in director.responders(330, 999, 'quiero una pizza de pepperoni')],
                             ['peperina'])
        self.assertEqual(director.responders(330, 999, 'me gusta la pizza'), [])  # chat stays to chance

    async def test_waitress_is_preferred_over_a_nearer_cook(self):
        manager, director = await self.make(usernames=('peperina', 'pizzeroia'))
        waitress, cook = manager.sessions
        cook.bot.personality = 'Pizzero amable: representa pedidos y entregas solo mediante dialogo.'
        cook.room_id = 330
        manager.world.bot_entered(cook.player_id, 330, [
            record(waitress.player_id, 'Peperina', 100, 250), record(cook.player_id, 'Viterbos', 350, 250),
            record(999, 'SyntheticHuman', 350, 250)])
        self.assertEqual([s.bot.username for s in director.responders(330, 999, 'una pizza de queso porfa')],
                         ['peperina'])
        director.continuity[(330, 999)] = (cook.index, director.clock())
        self.assertEqual([s.bot.username for s in director.responders(330, 999, 'y un refresco porfa')],
                         ['pizzeroia'])  # the server already serving this player keeps the order

    async def test_waitress_is_told_to_take_the_order(self):
        provider = FakeVoice([json.dumps({'say': 'Una de pepperoni, ya sale', 'do': None})])
        manager, director = await self.make(provider=provider)
        session = manager.sessions[0]
        await director.on_chat(session, 999, 'quiero una pizza de pepperoni')
        await asyncio.wait_for(director.rooms[330].queue.join(), 3)
        self.assertEqual(len(provider.calls), 1)
        turn = json.loads(provider.calls[0][0][-1]['content'])
        self.assertEqual(turn['instruccion_del_puesto'], ORDER_INSTRUCTION)
        self.assertEqual(session.send_chat.await_args.args[1], 'Una de pepperoni, ya sale')
        plain = json.loads(director.brains[0].messages(999, 'que calor hace')[-1]['content'])
        self.assertNotIn('instruccion_del_puesto', plain)


if __name__ == '__main__':
    unittest.main()
