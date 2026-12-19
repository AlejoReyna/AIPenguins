"""pgvector store against a real PostgreSQL; skipped unless BOTS_TEST_PG_DSN is set.

The default suite runs with --network none, so this never runs there. Run it with
scripts/test-rag-pgvector.sh, which starts a disposable pgvector container.
"""
import os
import unittest

from bots.vectorstore import PgVectorStore
from test_rag import DIM, BowEmbeddings, build_index

DSN = os.environ.get('BOTS_TEST_PG_DSN')


@unittest.skipUnless(DSN, 'set BOTS_TEST_PG_DSN to a disposable pgvector database')
class PgVectorStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.embedding = BowEmbeddings()
        self.store = PgVectorStore(DSN, self.embedding, DIM)
        self.addAsyncCleanup(self.store.close)
        await self.store.ensure_schema()
        self.index = build_index(self.embedding)

    async def test_sync_is_idempotent_and_replaces_a_changed_corpus(self):
        await self.store.sync_index(self.index)
        self.assertFalse(await self.store.sync_index(self.index))
        changed = dict(self.index, corpus_sha256='0' * 64, chunks=self.index['chunks'][:3])
        self.assertTrue(await self.store.sync_index(changed))
        self.assertEqual(len(await self.store.asimilarity_search('pizzas', k=10)), 3)
        self.assertTrue(await self.store.sync_index(self.index))

    async def test_search_matches_the_in_memory_store(self):
        from bots.vectorstore import IndexVectorStore
        await self.store.sync_index(self.index)
        memory = IndexVectorStore(self.index, self.embedding)
        for query in ('que pizzas de la casa venden', 'a que hora es el teatro', 'postres del cafe'):
            pg = await self.store.asimilarity_search_with_score(query, k=3)
            mem = await memory.asimilarity_search_with_score(query, k=3)
            self.assertEqual([d.id for d, _ in pg], [d.id for d, _ in mem], query)
            for (_, a), (_, b) in zip(pg, mem):
                self.assertAlmostEqual(a, b, places=4)

    async def test_a_connection_killed_by_the_server_reconnects_once(self):
        import psycopg
        await self.store.sync_index(self.index)
        pid = self.store._conn.info.backend_pid
        async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as other:
            await other.execute('SELECT pg_terminate_backend(%s)', (pid,))
        self.assertTrue(await self.store.asimilarity_search('teatro', k=1))
        self.assertNotEqual(self.store._conn.info.backend_pid, pid)


if __name__ == '__main__':
    unittest.main()
