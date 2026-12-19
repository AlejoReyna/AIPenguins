"""LangChain vector stores over the build-time knowledge index.

``PgVectorStore`` keeps the chunks in PostgreSQL with pgvector, in a dedicated
instance that is not the game database: Houdini's data and credentials never meet
the bots' retrieval path. ``IndexVectorStore`` holds the same vectors in memory; it
serves tests and the ``memory`` backend, and it is what a pgvector outage degrades to.

Both are read paths for the bots. The only write is :meth:`PgVectorStore.sync_index`
at startup, which replaces the table's contents with the image's index when the
corpus hash changed; the model can never write here.
"""
import asyncio
import json
import logging

from langchain_core.documents import Document
from langchain_core.vectorstores import VectorStore

logger = logging.getLogger('bots.vectorstore')

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_meta (
    key   text PRIMARY KEY,
    value text NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_chunks (
    id        text PRIMARY KEY,
    source    text NOT NULL,
    section   text NOT NULL,
    body      text NOT NULL,
    embedding vector({dim}) NOT NULL
);
"""
# No ANN index on purpose: with tens of chunks an exact scan is faster than HNSW
# and always returns the true nearest neighbours. Add one past ~10k rows.


def _document(entry, score):
    return Document(page_content=entry['text'], id=entry['id'],
                    metadata={'source': entry['source'], 'section': entry['section'],
                              'score': round(float(score), 4)})


class IndexVectorStore(VectorStore):
    """Exact cosine search over the precomputed, L2-normalized index vectors."""

    def __init__(self, index, embedding):
        self.index = index
        self._embedding = embedding
        self._entries = list(index['chunks'])

    @property
    def embeddings(self):
        return self._embedding

    def _search(self, vector, k):
        scored = [(sum(a * b for a, b in zip(vector, entry['vector'])), entry)
                  for entry in self._entries]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [(_document(entry, score), score) for score, entry in scored[:k]]

    async def asimilarity_search_with_score(self, query, k=4, **kwargs):
        return self._search(await self._embedding.aembed_query(query), k)

    def similarity_search_with_score(self, query, k=4, **kwargs):
        return self._search(self._embedding.embed_query(query), k)

    def similarity_search(self, query, k=4, **kwargs):
        return [doc for doc, _ in self.similarity_search_with_score(query, k)]

    async def asimilarity_search(self, query, k=4, **kwargs):
        return [doc for doc, _ in await self.asimilarity_search_with_score(query, k)]

    @classmethod
    def from_texts(cls, texts, embedding, metadatas=None, **kwargs):
        raise NotImplementedError('built from the precomputed index, not from raw texts')


def _vector_literal(vector):
    return '[' + ','.join(f'{float(x):.6f}' for x in vector) + ']'


class PgVectorStore(VectorStore):
    """pgvector search with one lazily opened, self-healing async connection.

    ``dsn`` comes from a Kubernetes Secret and is never logged. Each statement is
    bounded server-side (``statement_timeout``) on top of the caller's own timeout.
    """

    def __init__(self, dsn, embedding, dim, statement_timeout_ms=1000, connect_timeout=3):
        self._dsn = dsn
        self._embedding = embedding
        self.dim = int(dim)
        self.statement_timeout_ms = int(statement_timeout_ms)
        self.connect_timeout = int(connect_timeout)
        self._conn = None
        self._lock = asyncio.Lock()

    def __repr__(self):
        return f'PgVectorStore(dim={self.dim})'  # never the DSN

    @property
    def embeddings(self):
        return self._embedding

    async def _connection(self):
        import psycopg  # deferred: the memory backend and tests never need it
        if self._conn is None or self._conn.closed:
            self._conn = await psycopg.AsyncConnection.connect(
                self._dsn, autocommit=True, connect_timeout=self.connect_timeout,
                options=f'-c statement_timeout={self.statement_timeout_ms}',
                application_name='bots-rag')
        return self._conn

    async def _run(self, work):
        """Run ``work(conn)``; one reconnect if the connection was dropped."""
        import psycopg
        async with self._lock:
            for attempt in (1, 2):
                try:
                    return await work(await self._connection())
                except psycopg.OperationalError:
                    await self.close()
                    if attempt == 2:
                        raise

    async def close(self):
        conn, self._conn = self._conn, None
        if conn is not None and not conn.closed:
            await conn.close()

    async def ensure_schema(self):
        async def work(conn):
            await conn.execute(SCHEMA.format(dim=self.dim))
        await self._run(work)

    async def sync_index(self, index):
        """Make the table equal to the image's index; a no-op when already equal."""
        wanted = {'corpus_sha256': index['corpus_sha256'], 'model_sha256': index['model_sha256']}

        async def work(conn):
            async with conn.transaction():
                rows = await (await conn.execute('SELECT key, value FROM kb_meta')).fetchall()
                if {key: value for key, value in rows} == wanted:
                    return False
                await conn.execute('DELETE FROM kb_chunks')
                async with conn.cursor() as cursor:
                    await cursor.executemany(
                        'INSERT INTO kb_chunks (id, source, section, body, embedding) '
                        'VALUES (%s, %s, %s, %s, %s::vector)',
                        [(c['id'], c['source'], c['section'], c['text'], _vector_literal(c['vector']))
                         for c in index['chunks']])
                await conn.execute('DELETE FROM kb_meta')
                for key, value in wanted.items():
                    await conn.execute('INSERT INTO kb_meta (key, value) VALUES (%s, %s)', (key, value))
                return True
        changed = await self._run(work)
        logger.info('knowledge index %s (%d chunks)', 'synced' if changed else 'already current',
                    len(index['chunks']))
        return changed

    async def asimilarity_search_by_vector_with_score(self, vector, k=4):
        literal = _vector_literal(vector)

        async def work(conn):
            cursor = await conn.execute(
                'SELECT id, source, section, body, 1 - (embedding <=> %s::vector) AS score '
                'FROM kb_chunks ORDER BY embedding <=> %s::vector LIMIT %s', (literal, literal, int(k)))
            return await cursor.fetchall()
        rows = await self._run(work)
        return [(_document({'id': r[0], 'source': r[1], 'section': r[2], 'text': r[3]}, r[4]), float(r[4]))
                for r in rows]

    async def asimilarity_search_with_score(self, query, k=4, **kwargs):
        return await self.asimilarity_search_by_vector_with_score(
            await self._embedding.aembed_query(query), k)

    async def asimilarity_search(self, query, k=4, **kwargs):
        return [doc for doc, _ in await self.asimilarity_search_with_score(query, k)]

    def similarity_search(self, query, k=4, **kwargs):
        raise NotImplementedError('PgVectorStore is async-only; use asimilarity_search')

    @classmethod
    def from_texts(cls, texts, embedding, metadatas=None, **kwargs):
        raise NotImplementedError('built from the precomputed index, not from raw texts')


def index_summary(index):
    """Loggable description of an index (no texts, no vectors)."""
    return json.dumps({'chunks': len(index['chunks']), 'dim': index['dim'],
                       'corpus': index['corpus_sha256'][:12], 'model': index.get('model')})
