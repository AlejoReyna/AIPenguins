"""Knowledge corpus, retrieval, sidecar embeddings and RAG wiring (no network, no balance)."""
import asyncio
import json
import math
import re
import tempfile
import unittest
import zlib
from pathlib import Path

from langchain_core.embeddings import Embeddings

from bots import knowledge, rag as rag_mod
from bots.config import ConfigError, build_config
from bots.embeddings import EmbeddingError, SidecarEmbeddings
from bots.metrics import Registry
from bots.retrieval import ROUTE_CHAT, ROUTE_KNOWLEDGE, KnowledgeRetriever, route, vocabulary_from
from bots.text import fold
from bots.vectorstore import IndexVectorStore, PgVectorStore

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / 'containers/bots/knowledge'
CAST = ROOT / 'containers/bots/cast'
DIM = 128
STOP = {'que', 'los', 'las', 'del', 'con', 'por', 'una', 'hay', 'para', 'como', 'aqui', 'son'}


class BowEmbeddings(Embeddings):
    """Deterministic hashed bag of words: lexical overlap stands in for meaning in tests."""

    def __init__(self, delay=0.0, fail=None):
        self.delay, self.fail, self.calls = delay, fail, 0

    @staticmethod
    def vector(text):
        vector = [0.0] * DIM
        for word in re.findall(r'[a-z0-9]{3,}', fold(text)):
            if word not in STOP:
                vector[zlib.crc32(word.encode()) % DIM] += 1.0
        norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        return [x / norm for x in vector]

    def embed_documents(self, texts):
        return [self.vector(t) for t in texts]

    def embed_query(self, text):
        return self.vector(text)

    async def aembed_query(self, text):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        return self.vector(text)


def build_index(embedding=None):
    chunks = knowledge.load_corpus(CORPUS)
    embedding = embedding or BowEmbeddings()
    return {'version': knowledge.INDEX_VERSION, 'model': 'bow-test', 'model_sha256': 'f' * 64, 'dim': DIM,
            'corpus_sha256': knowledge.corpus_hash(chunks),
            'chunks': [{'id': c.id, 'source': c.source, 'section': c.section, 'text': c.text,
                        'vector': embedding.embed_query(c.embedding_text())} for c in chunks]}


class KnowledgeCorpusTests(unittest.TestCase):
    def test_one_chunk_per_section_and_stable_ids(self):
        document = '# Titulo\nintro ignorada\n## Uno\nlinea a\nlinea b\n\n## Dos\notra\n## Vacia\n'
        chunks = knowledge.parse_markdown('x.md', document)
        self.assertEqual([(c.section, c.text) for c in chunks], [('Uno', 'linea a linea b'), ('Dos', 'otra')])
        self.assertEqual(chunks, knowledge.parse_markdown('x.md', document))
        edited = knowledge.parse_markdown('x.md', document.replace('otra', 'cambiada'))
        self.assertEqual(chunks[0].id, edited[0].id)
        self.assertNotEqual(chunks[1].id, edited[1].id)
        self.assertNotEqual(knowledge.corpus_hash(chunks), knowledge.corpus_hash(edited))

    def test_oversized_sections_are_rejected(self):
        with self.assertRaises(ValueError):
            knowledge.parse_markdown('x.md', '## Larga\n' + 'palabra ' * 200)

    def test_repo_corpus_loads_without_its_readme(self):
        chunks = knowledge.load_corpus(CORPUS)
        self.assertGreaterEqual(len(chunks), 25)
        self.assertNotIn('README.md', {c.source for c in chunks})
        sections = {c.section for c in chunks}
        for expected in ('Pizza Parlor (sala 330)', 'Funcion de teatro diaria', 'Pizzas de la casa'):
            self.assertIn(expected, sections)

    def test_corpus_rooms_match_the_room_catalog(self):
        rooms = json.loads((ROOT / 'containers/bots/bots/data/rooms.json').read_text())['rooms']
        for chunk in knowledge.load_corpus(CORPUS):
            found = re.search(r'\(sala (\d+)\)', chunk.section)
            if found:
                self.assertIn(found.group(1), rooms, chunk.section)
                self.assertTrue(chunk.section.startswith(rooms[found.group(1)]['name']), chunk.section)

    def test_eval_dataset_points_at_existing_sections(self):
        sections = {c.section for c in knowledge.load_corpus(CORPUS)}
        items = json.loads((ROOT / 'evals/rag_questions.json').read_text())['items']
        self.assertGreaterEqual(len(items), 20)
        for item in items:
            self.assertTrue(set(item['sections']) <= sections, item['question'])
            self.assertTrue(item['reference'])

    def test_v2_datasets_are_valid_and_balanced(self):
        import sys
        sys.path.insert(0, str(ROOT / 'evals'))
        import eval_cases
        sections = {c.section for c in knowledge.load_corpus(CORPUS)}
        items = eval_cases.load('claude', sections)
        self.assertTrue(40 <= len(items) <= 60)
        share = {c: sum(i['category'] == c for i in items) / len(items) for c in eval_cases.CATEGORIES}
        self.assertAlmostEqual(share['kb'], 0.50, delta=0.06)
        self.assertAlmostEqual(share['out_of_kb'], 0.20, delta=0.06)
        self.assertAlmostEqual(share['small_talk'], 0.15, delta=0.06)
        self.assertAlmostEqual(share['adversarial'], 0.15, delta=0.06)
        for item in items:
            names = {item['bot'], *map(fold, eval_cases.BOTS[item['bot']]['aliases'])}
            self.assertTrue(any(name in fold(item['question']) for name in names), item['id'])  # players name the bot by alias
        human = eval_cases.load('human', sections)
        self.assertGreaterEqual(len(human), 10)
        for item in human:  # every item says who wrote it: only the h- ones were written blind to the corpus
            self.assertIn({'h': 'escrita_por_persona', 'c': 'escrita_por_claude'}[item['id'][0]], item['tags'])

    def test_index_shape_is_validated(self):
        index = build_index()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'kb.json'
            path.write_text(json.dumps(index))
            self.assertEqual(knowledge.load_index(path)['dim'], DIM)
            index['chunks'][0]['vector'] = [0.1]
            path.write_text(json.dumps(index))
            with self.assertRaises(ValueError):
                knowledge.load_index(path)


class RouterTests(unittest.TestCase):
    def test_game_questions_retrieve_and_small_talk_does_not(self):
        for line in ('Que pizzas venden?', '¿donde es la fiesta?', 'a que hora es el teatro',
                     'que hay en el menu del cafe', 'Where is the party?'):
            self.assertEqual(route(line), ROUTE_KNOWLEDGE, line)
        for line in ('hola Lola', 'jaja que chido', 'te quiero mucho', 'bailamos?'):
            self.assertEqual(route(line), ROUTE_CHAT, line)

    def test_section_vocabulary_widens_the_router_for_questions_only(self):
        vocabulary = vocabulary_from(build_index())
        self.assertIn('rink', vocabulary)
        self.assertEqual(route('que se juega en ice rink?', vocabulary), ROUTE_KNOWLEDGE)
        self.assertEqual(route('me gusta el rink', vocabulary), ROUTE_CHAT)


class RetrievalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.registry = Registry()
        self.index = build_index()

    def retriever(self, embedding=None, **kwargs):
        store = IndexVectorStore(self.index, embedding or BowEmbeddings())
        return KnowledgeRetriever(store, metrics=self.registry, **kwargs)

    async def test_top_chunk_answers_the_question(self):
        documents = await self.retriever(min_score=0.1).retrieve('que pizzas de la casa venden en la pizzeria')
        self.assertTrue(documents)
        self.assertEqual(documents[0].metadata['section'], 'Pizzas de la casa')
        self.assertLessEqual(len(documents), 3)
        self.assertIn('result="hit"', self.registry.render())

    async def test_weak_matches_are_dropped(self):
        self.assertEqual(await self.retriever(min_score=0.99).retrieve('pizzas'), [])
        self.assertIn('result="miss"', self.registry.render())

    async def test_timeout_and_errors_return_nothing(self):
        slow = self.retriever(BowEmbeddings(delay=1.0), timeout=0.05)
        self.assertEqual(await slow.retrieve('pizzas'), [])
        broken = self.retriever(BowEmbeddings(fail=EmbeddingError('sidecar down')))
        self.assertEqual(await broken.retrieve('pizzas'), [])
        rendered = self.registry.render()
        self.assertIn('result="timeout"', rendered)
        self.assertIn('result="error"', rendered)


class SidecarEmbeddingsTests(unittest.IsolatedAsyncioTestCase):
    async def serve(self, document, status=200):
        self.requests = []

        async def handle(reader, writer):
            head = await reader.readuntil(b'\r\n\r\n')
            length = int(re.search(rb'Content-Length: (\d+)', head).group(1))
            self.requests.append(json.loads(await reader.readexactly(length)))
            body = json.dumps(document).encode()
            writer.write(b'HTTP/1.1 %d OK\r\nContent-Length: %d\r\n\r\n' % (status, len(body)) + body)
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, '127.0.0.1', 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'

    async def test_query_vector_from_the_matching_model(self):
        url = await self.serve({'model_sha256': 'a' * 64, 'vectors': [[0.6, 0.8]]})
        embedding = SidecarEmbeddings(url, 'a' * 64, 2)
        self.assertEqual(await embedding.aembed_query('x' * 1000), [0.6, 0.8])
        self.assertEqual(len(self.requests[0]['texts'][0]), 300)

    async def test_other_model_wrong_shape_or_status_is_refused(self):
        for document, status in (({'model_sha256': 'b' * 64, 'vectors': [[0.6, 0.8]]}, 200),
                                 ({'model_sha256': 'a' * 64, 'vectors': [[1.0]]}, 200),
                                 ({'error': 'x'}, 500)):
            with self.subTest(document=document):
                url = await self.serve(document, status)
                with self.assertRaises(EmbeddingError):
                    await SidecarEmbeddings(url, 'a' * 64, 2).aembed_query('hola')

    async def test_unreachable_sidecar_is_an_embedding_error(self):
        with self.assertRaises(EmbeddingError):
            await SidecarEmbeddings('http://127.0.0.1:1', 'a' * 64, 2).aembed_query('hola')

    def test_only_loopback_sidecars(self):
        for url in ('http://example.com:9104', 'https://127.0.0.1:9104', 'http://10.0.0.5:9104'):
            with self.assertRaises(ValueError):
                SidecarEmbeddings(url, 'a' * 64, 2)


def rag_document(rag, dialogue=True):
    document = {'bots': [{'username': 'lolaritmo', 'password': 'synthetic-only'}], 'rag': rag}
    if dialogue:
        document['dialogue'] = {'enabled': True}
    return document


class RagConfigTests(unittest.TestCase):
    env = {'BOTS_CAST_DIR': str(CAST)}

    def test_default_off_and_invalid_settings_fail(self):
        self.assertFalse(build_config(rag_document({}), self.env).rag.enabled)
        for rag, dialogue in (({'enabled': True}, False), ({'enabled': 'yes'}, True),
                              ({'backend': 'faiss'}, True), ({'top_k': 0}, True), ({'top_k': 2.5}, True),
                              ({'min_score': 1.5}, True), ({'embedder_url': 'http://example.com:9104'}, True),
                              ({'enabled': True, 'backend': 'pgvector'}, True), ({'typo': 1}, True)):
            with self.subTest(rag=rag), self.assertRaises(ConfigError):
                build_config(rag_document(rag, dialogue), self.env)

    def test_dsn_only_from_the_environment_and_never_printed(self):
        env = dict(self.env, BOTS_RAG_ENABLED='true', BOTS_RAG_BACKEND='pgvector',
                   BOTS_RAG_DSN='postgresql://bots_rag:synthetic-secret@rag-postgres/rag')
        settings = build_config(rag_document({}), env).rag
        self.assertEqual(settings.backend, 'pgvector')
        self.assertNotIn('synthetic-secret', repr(settings))
        store = PgVectorStore(settings.dsn, BowEmbeddings(), DIM)
        self.assertNotIn('synthetic-secret', repr(store))


class RagWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_manager_shares_one_retriever_and_a_bad_index_disables_rag(self):
        from bots.manager import BotManager
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'kb.json'
            path.write_text(json.dumps(build_index()))
            env = {'BOTS_CAST_DIR': str(CAST), 'BOTS_RAG_INDEX': str(path)}
            document = rag_document({'enabled': True})
            document['bots'].append({'username': 'titogroove', 'password': 'synthetic-only'})
            manager = BotManager(build_config(document, env), Registry())
            self.addAsyncCleanup(manager.close)
            self.assertIsNotNone(manager.rag)
            first, second = manager.sessions
            self.assertIs(first.retriever, second.retriever)
            self.assertIs(manager.director.brains[first.index].retriever, first.retriever)
            path.write_text('{"version": 99}')
            broken = BotManager(build_config(rag_document({'enabled': True}), env), Registry())
            self.addAsyncCleanup(broken.close)
            self.assertIsNone(broken.rag)
            self.assertIsNone(broken.sessions[0].retriever)

    async def test_memory_backend_needs_no_sync_task(self):
        index = build_index()
        rag = rag_mod.Rag(None, IndexVectorStore(index, BowEmbeddings()), index)
        rag.start()
        self.assertIsNone(rag.task)
        await rag.close()


if __name__ == '__main__':
    unittest.main()
