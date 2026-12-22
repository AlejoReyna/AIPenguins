"""Read-only lookups: one bounded round through the real graph and a loopback Claude."""
import json
import unittest

from bots.config import ConfigError, build_config
from bots.metrics import Registry
from bots.provider import ClaudeClient
from bots.retrieval import KnowledgeRetriever
from bots.spend import SpendLedger
from bots.vectorstore import IndexVectorStore
from support import config_document_world
from test_brain import FakeVoice, fixture
from test_provider import FakeKimi
from test_rag import BowEmbeddings, build_index

USAGE = {'input_tokens': 700, 'output_tokens': 30}


def asks(*calls):
    return 200, json.dumps({'stop_reason': 'tool_use', 'usage': USAGE, 'content': [
        {'type': 'text', 'text': 'Dejame ver'},
        *({'type': 'tool_use', 'id': f'toolu_{n}', 'name': name, 'input': args}
          for n, (name, args) in enumerate(calls))]}).encode()


def says(line):
    return 200, json.dumps({'stop_reason': 'end_turn', 'usage': USAGE, 'content': [
        {'type': 'text', 'text': json.dumps({'say': line, 'do': None})}]}).encode()


class ToolRoundTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = FakeKimi()
        await self.server.start()
        self.addAsyncCleanup(self.server.stop)
        self.ledger = SpendLedger(None)
        self.manager = fixture(provider=ClaudeClient(
            f'http://127.0.0.1:{self.server.port}/v1', 'synthetic', retries=0, ledger=self.ledger))
        self.addAsyncCleanup(self.manager.close)
        self.session = self.manager.sessions[0]  # lolaritmo
        self.session.tools_enabled = True
        self.registry = Registry()
        self.session.metrics.registry = self.registry
        self.session.retriever = KnowledgeRetriever(
            IndexVectorStore(build_index(), BowEmbeddings()), min_score=0.1, metrics=self.registry)
        self.brain = self.manager.director.brains[self.session.index]

    def payload(self, call):
        return self.server.requests[call][3]

    def results(self):
        return [json.loads(block['content']) for block in self.payload(1)['messages'][-1]['content']]

    async def test_a_lookup_then_the_answer(self):
        self.server.responses = [asks(('ubicar_pinguino', {'nombre': 'Tito'})), says('Tito anda en la Disco')]
        target = self.manager.sessions[1]
        answer = await self.brain.reply(999, 'Lola, has visto a tu amigo?')
        self.assertEqual((answer.say, answer.source), ('Tito anda en la Disco', 'llm'))
        first, second = self.payload(0), self.payload(1)
        self.assertEqual({tool['name'] for tool in first['tools']}, {'buscar_conocimiento', 'ubicar_pinguino'})
        self.assertEqual(first['tool_choice'], {'type': 'auto'})
        self.assertNotIn('No hay herramientas', first['system'][0]['text'])
        # The second completion must answer, with the call and its result in the history.
        self.assertEqual(second['tool_choice'], {'type': 'none'})
        self.assertEqual(second['tools'], first['tools'])
        self.assertEqual(second['messages'][-2]['content'][0]['id'], 'toolu_0')
        self.assertEqual(second['messages'][-1]['content'][0]['tool_use_id'], 'toolu_0')
        self.assertEqual(self.results()[0]['resultado']['pinguino'], target.bot.nickname)
        self.assertEqual(self.ledger.requests_day, 2)
        self.assertIn('bots_tool_calls_total{result="ok",tool="ubicar_pinguino"} 1', self.registry.render())

    async def test_knowledge_lookup_returns_the_chunks(self):
        self.server.responses = [asks(('buscar_conocimiento', {'consulta': 'pizzas de la casa'})), says('Hay de queso')]
        answer = await self.brain.reply(999, 'Lola, algo rico para mi?')
        self.assertEqual(answer.say, 'Hay de queso')
        self.assertEqual(self.results()[0]['resultado'][0]['tema'], 'Pizzas de la casa')

    async def test_retrieved_knowledge_is_not_offered_again(self):
        self.server.responses = [says('Hay de queso')]
        await self.brain.reply(999, 'que pizzas de la casa venden en la pizzeria?')
        self.assertEqual([tool['name'] for tool in self.payload(0)['tools']], ['ubicar_pinguino'])
        self.assertEqual(len(self.server.requests), 1)

    async def test_people_cannot_be_located(self):
        self.server.responses = [asks(('ubicar_pinguino', {'nombre': 'SyntheticHuman'})), says('No lo se')]
        await self.brain.reply(999, 'Lola, busca a mi amigo')
        self.assertEqual(self.results(), [{'resultado': 'sin datos; no inventes'}])

    async def test_a_penguin_only_tells_what_its_character_knows(self):
        director, stranger = self.manager.director, self.manager.sessions[2]
        director.knows = lambda *_: False
        self.assertEqual(director.locate(self.session, stranger.bot.nickname)['sala'], 'no lo sabes')

    async def test_bad_calls_are_answered_without_running(self):
        self.server.responses = [asks(('borrar_todo', {}), ('ubicar_pinguino', {'nombre': 5}),
                                      ('ubicar_pinguino', {'nombre': 'Tito'})), says('Ni idea')]
        answer = await self.brain.reply(999, 'Lola, cuentame algo')
        self.assertEqual(answer.say, 'Ni idea')
        self.assertEqual([set(result) for result in self.results()], [{'error'}] * 3)  # the third is over the cap
        self.assertIn('tool="unknown"', self.registry.render())

    async def test_a_model_that_insists_falls_back(self):
        self.server.responses = [asks(('ubicar_pinguino', {'nombre': 'Tito'}))]
        answer = await self.brain.reply(999, 'Lola, cuentame algo')
        self.assertEqual(answer.source, 'local')
        self.assertEqual(len(self.server.requests), 2)

    async def test_a_failure_after_the_lookup_falls_back(self):
        self.server.responses = [asks(('ubicar_pinguino', {'nombre': 'Tito'})), (400, b'{}')]
        self.assertEqual((await self.brain.reply(999, 'Lola, cuentame algo')).source, 'local')

    async def test_off_greetings_and_scenes_offer_nothing(self):
        self.server.responses = [says('Hola')]
        await self.brain.reply(999, '', greeting=True)
        await self.brain.scene([self.manager.director.brains[1]])
        self.session.tools_enabled = False
        await self.brain.reply(999, 'Lola, cuentame algo')
        for request in self.server.requests:
            self.assertNotIn('tools', request[3])
            self.assertIn('No hay herramientas', request[3]['system'][0]['text'])

    async def test_kimi_never_gets_tools(self):
        self.session.provider = FakeVoice()
        await self.brain.reply(999, 'Lola, cuentame algo')
        self.assertIn('No hay herramientas', self.session.provider.calls[0][0][0]['content'])


class ToolConfigTests(unittest.TestCase):
    def test_tools_need_claude(self):
        document = config_document_world(6112)
        self.assertFalse(build_config(document, {}).tools_enabled)
        self.assertTrue(build_config(document, {'BOTS_TOOLS_ENABLED': 'true', 'BOTS_PROVIDER': 'anthropic'}).tools_enabled)
        for env in ({'BOTS_TOOLS_ENABLED': 'true'}, {'BOTS_TOOLS_ENABLED': 'quiza'}):
            with self.assertRaises(ConfigError):
                build_config(document, env)


if __name__ == '__main__':
    unittest.main()
