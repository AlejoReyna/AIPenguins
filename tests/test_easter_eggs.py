"""The price joke: always whole, never sent to the model, only for price questions."""
import random
import unittest

from bots import easter_eggs, reply_graph, spend
from bots.safety import check_local_line
from test_brain import FakeVoice, fixture


class PriceJokeTests(unittest.IsolatedAsyncioTestCase):
    def test_only_price_questions_trigger_it(self):
        for line in ('¿A cuánto el kilo de café?', 'juanito cuanto cuesta un capu', '¿Cuánto vale la pizza?', 'que precio tiene',
                     'a cuanto la rebanada', 'precios?', 'how much is the coffee?', "what's the price"):
            self.assertTrue(easter_eggs.asks_price(line), line)
        for line in ('cuando sale la actualizacion', 'a cuanto estamos hoy', 'cuantos jugadores hay', 'me regalas monedas',
                     'quiero una pizza', 'vale, nos vemos', 'how much do you like me', 'eres mi amigo'):
            self.assertFalse(easter_eggs.asks_price(line), line)

    def test_lines_fit_the_balloon_and_pass_the_filter(self):
        for line in easter_eggs.PRICE_LINES + easter_eggs.PRICE_LINES_EN:
            self.assertLessEqual(len(line), 54, line)
            self.assertIsNone(check_local_line(line, 54), line)

    def test_language_and_no_repeats_in_a_group(self):
        rng = random.Random(3)
        self.assertIn(easter_eggs.price_line('how much is it', rng), easter_eggs.PRICE_LINES_EN)
        heard = [('Juanito', line) for line in easter_eggs.PRICE_LINES[:2]]
        self.assertEqual(easter_eggs.price_line('cuanto cuesta', rng, heard), easter_eggs.PRICE_LINES[2])

    async def test_the_graph_answers_without_the_model(self):
        voice = FakeVoice()
        manager = fixture(provider=voice)
        self.addAsyncCleanup(manager.close)
        brain = manager.director.brains[manager.sessions[0].index]
        for model in (True, False):
            state = await reply_graph.REPLY_GRAPH.ainvoke(
                {'sender_id': 9, 'message': 'cuanto cuesta la pizza', 'greeting': False, 'group': False, 'heard': (),
                 'priority': spend.P0, 'model': model}, config={'configurable': {'brain': brain}})
            self.assertIn(state['answer'].say, easter_eggs.PRICE_LINES)
        self.assertEqual(voice.calls, [])


if __name__ == '__main__':
    unittest.main()
