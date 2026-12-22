"""LangGraph reply graph and the LangChain chat-model adapter (simulated voices only)."""
import asyncio
import json
import unittest

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from bots import reply_graph, spend
from bots.brain import KNOWLEDGE_PREFIX
from bots.chat_model import ProviderChatModel, to_provider_messages
from bots.metrics import Registry
from bots.provider import MoonshotClient, ProviderError, SimulatedProvider
from bots.retrieval import KnowledgeRetriever
from bots.vectorstore import IndexVectorStore
from test_brain import FakeVoice, fixture
from test_rag import BowEmbeddings, build_index


class ChatModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_messages_round_trip_and_usage(self):
        provider = SimulatedProvider(replies=['{"say":"Hola","do":null}'])
        model = ProviderChatModel(provider=provider)
        result = await model.ainvoke([SystemMessage('reglas'), HumanMessage('hola'), AIMessage('previo'),
                                      HumanMessage('otra')], priority=spend.P1)
        self.assertEqual(result.content, '{"say":"Hola","do":null}')
        self.assertEqual(provider.messages_received[-1], [
            {'role': 'system', 'content': 'reglas'}, {'role': 'user', 'content': 'hola'},
            {'role': 'assistant', 'content': 'previo'}, {'role': 'user', 'content': 'otra'}])
        self.assertEqual(result.usage_metadata, {'input_tokens': 64, 'output_tokens': 12, 'total_tokens': 76})
        self.assertEqual(result.response_metadata['priority'], spend.P1)

    async def test_provider_errors_propagate_unchanged_and_tools_are_refused(self):
        model = ProviderChatModel(provider=SimulatedProvider(fail_kinds=['budget']))
        with self.assertRaises(ProviderError) as caught:
            await model.ainvoke([HumanMessage('hola')])
        self.assertEqual(caught.exception.kind, 'budget')
        with self.assertRaises(NotImplementedError):
            model.bind_tools([])
        with self.assertRaises(ValueError):
            to_provider_messages([HumanMessage(content=[{'type': 'image_url', 'image_url': 'x'}])])

    async def test_moonshot_client_keeps_its_retries_behind_langchain(self):
        """A 429 then a 200 from a loopback stand-in: one retry, one answer, no real API."""
        statuses = [429, 200]
        seen = []

        async def handle(reader, writer):
            head = await reader.readuntil(b'\r\n\r\n')
            length = int(head.split(b'Content-Length: ')[1].split(b'\r\n')[0])
            seen.append(json.loads(await reader.readexactly(length)))
            status = statuses.pop(0)
            body = json.dumps({'choices': [{'message': {'content': 'ok'}}],
                               'usage': {'prompt_tokens': 10, 'completion_tokens': 2}}).encode()
            writer.write(b'HTTP/1.1 %d X\r\nContent-Length: %d\r\n\r\n' % (status, len(body)) + body)
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, '127.0.0.1', 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        client = MoonshotClient(f'http://127.0.0.1:{port}/v1', 'synthetic-key', retries=1, retry_wait=0.01)
        result = await ProviderChatModel(provider=client).ainvoke([HumanMessage('hola')])
        self.assertEqual(result.content, 'ok')
        self.assertEqual(len(seen), 2)
        self.assertNotIn('tools', seen[-1])
        self.assertEqual(seen[-1]['messages'], [{'role': 'user', 'content': 'hola'}])


class ReplyGraphTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.voice = FakeVoice([json.dumps({'say': 'Hay pizza de queso y hawaiana', 'do': None})])
        self.manager = fixture(provider=self.voice)
        self.addAsyncCleanup(self.manager.close)
        self.session = self.manager.sessions[0]
        self.brain = self.manager.director.brains[self.session.index]
        self.registry = Registry()
        self.session.metrics.registry = self.registry
        self.embedding = BowEmbeddings()
        self.session.retriever = KnowledgeRetriever(
            IndexVectorStore(build_index(), self.embedding), min_score=0.1, metrics=self.registry)

    def knowledge_in(self, call=-1):
        messages, _priority = self.voice.calls[call]
        return [m for m in messages if m['content'].startswith(KNOWLEDGE_PREFIX)]

    async def test_topology(self):
        graph = reply_graph.REPLY_GRAPH.get_graph()
        self.assertEqual(set(graph.nodes) - {'__start__', '__end__'},
                         {'classify', 'ai_answer', 'price_joke', 'local', 'retrieve', 'generate', 'tools', 'validate', 'fallback'})
        edges = {(e.source, e.target) for e in graph.edges}
        for edge in (('__start__', 'classify'), ('classify', 'retrieve'), ('retrieve', 'generate'),
                     ('generate', 'validate'), ('generate', 'fallback'), ('generate', 'tools'), ('tools', 'generate'), ('validate', '__end__')):
            self.assertIn(edge, edges)

    async def test_game_question_retrieves_and_sends_knowledge_as_data(self):
        answer = await self.brain.reply(999, 'Lola, que pizzas de la casa venden en la pizzeria?')
        self.assertEqual((answer.say, answer.source), ('Hay pizza de queso y hawaiana', 'llm'))
        [block] = self.knowledge_in()
        chunks = json.loads(block['content'][len(KNOWLEDGE_PREFIX):])
        self.assertEqual(chunks[0]['tema'], 'Pizzas de la casa')
        messages, priority = self.voice.calls[-1]
        self.assertEqual(priority, spend.P0)
        self.assertEqual(messages.index(block), 3)  # after rules, card and situation
        self.assertIn('route="knowledge"', self.registry.render())

    async def test_small_talk_and_greetings_skip_retrieval(self):
        await self.brain.reply(999, 'Lola, jaja te quiero mucho')
        await self.brain.reply(999, 'donde es la fiesta?', greeting=True)
        self.assertEqual(self.embedding.calls, 0)
        self.assertEqual(self.knowledge_in(0) + self.knowledge_in(1), [])
        self.assertIn('route="chat"', self.registry.render())

    async def test_retrieval_failure_still_answers_without_knowledge(self):
        self.embedding.fail = OSError('sidecar down')
        answer = await self.brain.reply(999, 'que hay en el menu del cafe?')
        self.assertEqual(answer.source, 'llm')
        self.assertEqual(self.knowledge_in(), [])
        self.assertIn('result="error"', self.registry.render())

    async def test_provider_error_takes_the_fallback_node(self):
        self.voice.responses = [ProviderError('budget')]
        answer = await self.brain.reply(999, 'que pizzas venden?')
        self.assertEqual(answer.source, 'local')
        self.assertIn(answer.say, self.session.bot.fallbacks)
        self.assertIn('route="fallback"', self.registry.render())

    async def test_honesty_and_model_off_never_reach_retrieval_or_provider(self):
        await self.brain.reply(999, 'Lola, eres un bot de verdad? que pizzas venden?')
        await self.brain.reply(999, 'que pizzas venden?', model=False)
        self.assertEqual(self.voice.calls, [])
        self.assertEqual(self.embedding.calls, 0)

    async def test_retrieved_text_cannot_smuggle_a_link_or_a_long_line(self):
        self.voice.responses = [json.dumps({'say': 'Mira el menu en pizza.example.com ' * 3, 'do': 'dance'})]
        answer = await self.brain.reply(999, 'que pizzas venden?')
        self.assertEqual((answer.source, answer.action), ('local', None))
        self.assertNotIn('example.com', answer.say)
        self.assertLessEqual(len(answer.say), self.brain.maximum)

    async def test_without_a_retriever_the_graph_behaves_as_before(self):
        self.session.retriever = None
        await self.brain.reply(999, 'que pizzas venden?')
        self.assertEqual(self.knowledge_in(), [])

    async def test_simulated_provider_is_called_but_never_published_as_llm(self):
        self.session.provider = SimulatedProvider()
        answer = await self.brain.reply(999, 'que pizzas venden?')
        self.assertEqual(answer.source, 'local')
        self.assertEqual(self.session.provider.calls, 1)
        sent = self.session.provider.messages_received[-1]
        self.assertTrue(any(m['content'].startswith(KNOWLEDGE_PREFIX) for m in sent))


if __name__ == '__main__':
    unittest.main()
