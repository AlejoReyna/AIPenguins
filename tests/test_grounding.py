"""Penguins only state numbers they were given, and always know their own menu."""
import datetime
import random
import unittest

from langchain_core.documents import Document

from bots import grounding, reply_graph, spend
from bots.brain import KNOWLEDGE_PREFIX, POST_PREFIX
from bots.retrieval import ROUTE_KNOWLEDGE, KnowledgeRetriever, posts_from, route, vocabulary_from
from bots.vectorstore import IndexVectorStore
from test_brain import FakeVoice, fixture
from test_rag import BowEmbeddings, build_index

EVIDENCE = 'Todos los dias a las 20:00 (hora del servidor). Sala 340. {"hora": "2026-12-22T17:03+00:00"} soy nivel 77'



class GraphCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager = fixture(provider=FakeVoice([]))
        self.addAsyncCleanup(self.manager.close)
        self.session = self.manager.sessions[0]
        self.brain = self.manager.director.brains[self.session.index]


class NumberTests(unittest.TestCase):
    def test_invented_numbers_are_caught(self):
        for line in ('Un capuchino cuesta 150 monedas', 'Cuesta 5 monedas', 'Son $3', 'Vale diez monedas',
                     'Abrimos a las 9', 'Cierro a las 12', 'Cierro a las once', 'La obra es a las 21:00', 'It opens at 7 pm', 'Hay 45 pinguinos'):
            self.assertTrue(grounding.unsupported_number(line, EVIDENCE), line)

    def test_given_numbers_and_plain_talk_pass(self):
        for line in ('Es a las 20:00 en The Mall', 'A las 8 de la noche', 'A las ocho', 'Vamos a la pista', 'At 8 pm!', 'Sala 340, te espero',
                     'Son las 17:03', 'Nivel 77, que crack!', 'Dame esos 5!', 'Te cuento 3 secretos', 'Hola!'):
            self.assertFalse(grounding.unsupported_number(line, EVIDENCE), line)

    def test_the_unknown_lines_fit_the_chat_box_in_both_languages(self):
        for line in grounding.UNKNOWN + grounding.UNKNOWN_EN:
            self.assertLessEqual(len(line), 54, line)
        self.assertIn(grounding.unknown_line('how much is the coffee?', random.Random(1)), grounding.UNKNOWN_EN)
        self.assertIn(grounding.unknown_line('cuanto cuesta', random.Random(1)), grounding.UNKNOWN)


class PostTests(GraphCase):
    def wire(self, room, *replies):
        index = build_index()
        self.session.bot.room = room
        self.session.provider = FakeVoice(list(replies))
        self.session.retriever = KnowledgeRetriever(
            IndexVectorStore(index, BowEmbeddings()), vocabulary=vocabulary_from(index), posts=posts_from(index))

    async def ask(self, message):
        state = await reply_graph.REPLY_GRAPH.ainvoke(
            {'sender_id': 9, 'message': message, 'greeting': False, 'group': False, 'heard': (),
             'priority': spend.P0, 'model': True}, config={'configurable': {'brain': self.brain}})
        return state['answer']

    async def test_a_counter_always_gets_its_menu_and_order_rules(self):
        self.wire(110, '{"say":"Hola","do":null}')
        await self.ask('hola')
        sent = [m['content'] for m in self.session.provider.calls[0][0]]
        post = [content for content in sent if content.startswith(POST_PREFIX)]
        self.assertEqual(len(post), 1)
        self.assertIn('capuchino', post[0])
        self.assertIn('Nada tiene precio', post[0])
        self.assertNotIn('Calzone', post[0])

    async def test_other_rooms_get_no_menu(self):
        self.wire(120, '{"say":"Hola","do":null}')
        await self.ask('hola')
        self.assertFalse(any(m['content'].startswith(POST_PREFIX) for m in self.session.provider.calls[0][0]))

    async def test_an_invented_price_becomes_i_do_not_know(self):
        self.wire(110, '{"say":"Un capuchino cuesta 150 monedas","do":"dance"}')
        answer = await self.ask('cuanto cuesta un capuchino')
        self.assertIn(answer.say, grounding.UNKNOWN)
        self.assertEqual((answer.action, answer.source), (None, 'local'))

    async def test_a_time_from_the_knowledge_base_is_kept(self):
        self.wire(120, '{"say":"Es a las 20:00 en The Mall","do":null}')
        self.assertEqual((await self.ask('a que hora es la funcion de teatro diaria')).say, 'Es a las 20:00 en The Mall')


class PromptTests(GraphCase):
    async def test_the_situation_names_the_weekday(self):
        now = datetime.datetime(2026, 12, 22, 17, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(self.brain.situation(now)['dia'], 'martes')

    async def test_rules_allow_not_knowing(self):
        self.assertIn('di en personaje que no lo sabes', self.brain.rules())

    async def test_corpus_synonyms_widen_the_router(self):
        vocabulary = vocabulary_from(build_index())
        self.assertEqual(route('quienes salen en la obra', vocabulary), ROUTE_KNOWLEDGE)

    async def test_the_same_section_is_not_sent_twice(self):
        index = build_index()
        self.session.bot.room = 330
        self.session.retriever = KnowledgeRetriever(IndexVectorStore(index, BowEmbeddings()), posts=posts_from(index))
        menu = Document(page_content='x', metadata={'section': 'Pizzas de la casa'})
        sent = self.brain.messages(9, 'pizzas?', knowledge=[menu])
        self.assertFalse(any(m['content'].startswith(KNOWLEDGE_PREFIX) for m in sent))


if __name__ == '__main__':
    unittest.main()
