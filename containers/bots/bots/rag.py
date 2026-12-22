"""Wiring for opt-in retrieval: index -> embeddings -> vector store -> retriever.

Any failure here disables RAG and keeps the service running; the reply graph
then behaves exactly as it did without retrieval.
"""
import asyncio
import logging

from . import knowledge
from .embeddings import SidecarEmbeddings
from .retrieval import KnowledgeRetriever, posts_from, vocabulary_from
from .vectorstore import IndexVectorStore, PgVectorStore, index_summary

logger = logging.getLogger('bots.rag')

SYNC_RETRY_SECONDS = 60.0


class Rag:
    def __init__(self, retriever, store, index):
        self.retriever = retriever
        self.store = store
        self.index = index
        self.task = None

    def start(self):
        if isinstance(self.store, PgVectorStore) and self.task is None:
            self.task = asyncio.create_task(self._sync_loop(), name='rag-sync')

    async def _sync_loop(self):
        """Create the schema and load the image's index, retrying while the database is down."""
        while True:
            try:
                await self.store.ensure_schema()
                await self.store.sync_index(self.index)
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning('knowledge sync failed (%s); retrying in %ds',
                               type(error).__name__, SYNC_RETRY_SECONDS)
                await asyncio.sleep(SYNC_RETRY_SECONDS)

    async def close(self):
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if isinstance(self.store, PgVectorStore):
            await self.store.close()


def build(settings, metrics=None):
    """A ``Rag`` for ``config.RagConfig``, or None when off or misconfigured."""
    if not settings.enabled:
        return None
    try:
        index = knowledge.load_index(settings.index_path)
    except (OSError, ValueError) as error:
        logger.error('knowledge retrieval disabled: index unreadable (%s)', type(error).__name__)
        return None
    embedding = SidecarEmbeddings(settings.embedder_url, index['model_sha256'], index['dim'],
                                  timeout=settings.timeout_seconds)
    if settings.backend == 'pgvector':
        store = PgVectorStore(settings.dsn, embedding, index['dim'])
    else:
        store = IndexVectorStore(index, embedding)
    retriever = KnowledgeRetriever(store, top_k=settings.top_k, min_score=settings.min_score,
                                   timeout=settings.timeout_seconds, metrics=metrics,
                                   vocabulary=vocabulary_from(index), posts=posts_from(index))
    logger.info('knowledge retrieval on: backend=%s %s', settings.backend, index_summary(index))
    return Rag(retriever, store, index)
