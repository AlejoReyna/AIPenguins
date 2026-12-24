"""Knowledge retrieval for the reply graph: a local router plus a bounded vector search.

The router is deterministic and costs nothing: no model call decides whether to
retrieve. It sends a line to retrieval when it reads as a question about Glaciar
(places, events, menus, how to play); small talk skips it. Retrieval can only add
context: a timeout, a sidecar or database outage, or a weak match all return no
chunks, and the reply goes on exactly as it did before RAG existed.
"""
import asyncio
import logging
import re
import time

from langchain_core.documents import Document

from . import metrics as metrics_mod
from . import orders, text

logger = logging.getLogger('bots.retrieval')

ROUTE_KNOWLEDGE = 'knowledge'
ROUTE_CHAT = 'chat'

# Folded text (lowercase, no accents). Topic words that only appear in game questions.
_TOPICS = (r'sala|salas|cuarto|lugar|donde|adonde|como llego|como voy|como se llega|mapa'
           r'|evento|eventos|fiesta|teatro|funcion|carrera|trineo|dojo|ninja|horarios?|horas?|cuando|hoy'
           r'|menu|carta|comida|comer|bebida|tomar|pizza|pizzeria|cafe|cafeteria|postre|pedir|pedido|venden|sirven'
           r'|muelle|plaza|mall|centro|pista|hielo|fuertes|disco|discoteca|lounge|libros|biblioteca|puffle|mascota|faro|teleferico'
           r'|como (?:juego|se juega|hablo|funciona)|reglas|ayuda|que hay|que se hace|que puedo hacer'
           r'|monedas|regalar|regalas|regalame|objetos|comprar|olvida|olvides|olvidar'
           r'|where|when|event|party|menu|food|drink|room|how do i|what is there|schedule')
# Dishes and drinks come from the order detector, so both stay in step.
_TOPIC_RE = re.compile(r'\b(?:' + _TOPICS + '|' + orders._FOOD + r')\b')
_QUESTION_RE = re.compile(r'\?|\b(?:que|cual|cuales|donde|cuando|como|quien|quienes|cuantos?|cuantas?|hay|what|where|when|how|which)\b')


# Synonyms players use, written inside a section: «Tambien le dicen: obra, show.»
_ALSO_RE = re.compile(r'tambien le dicen: ([^.]*)\.')
# Room of a counter -> corpus file with its menu and how orders work there.
_POSTS = {110: 'cafe.md', 330: 'pizzeria.md'}


def route(message, vocabulary=frozenset()):
    """``knowledge`` for a game question, ``chat`` for everything else."""
    folded = text.fold(message)
    if _TOPIC_RE.search(folded):
        return ROUTE_KNOWLEDGE
    words = set(re.findall(r'[a-z0-9]{4,}', folded))
    if vocabulary and words & vocabulary and _QUESTION_RE.search(folded):
        return ROUTE_KNOWLEDGE
    return ROUTE_CHAT


def vocabulary_from(index):
    """Words of the section titles (room names like «Ski», «Dock», «Rink») and of the corpus's
    own «Tambien le dicen: ...» synonyms widen the router."""
    words = set()
    for chunk in index.get('chunks', ()):
        words.update(re.findall(r'[a-z0-9]{4,}', text.fold(chunk['section'])))
        for also in _ALSO_RE.findall(text.fold(chunk.get('text', ''))):
            words.update(re.findall(r'[a-z0-9]{4,}', also))
    return frozenset(words - {'sala', 'como', 'menu', 'para'})


def posts_from(index):
    """{room: documents} a penguin posted at a counter always gets, whatever the search finds."""
    posts = {}
    for room, source in _POSTS.items():
        found = [Document(page_content=chunk['text'], metadata={'source': source, 'section': chunk['section']})
                 for chunk in index.get('chunks', ()) if chunk.get('source') == source]
        if found:
            posts[room] = tuple(found)
    return posts


class KnowledgeRetriever:
    """Top-k chunks above ``min_score``, or nothing; never raises."""

    def __init__(self, store, top_k=3, min_score=0.35, timeout=1.5, metrics=None, vocabulary=frozenset(),
                 posts=None):
        self.store = store
        self.top_k = int(top_k)
        self.min_score = float(min_score)
        self.timeout = float(timeout)
        self.metrics = metrics
        self.vocabulary = frozenset(vocabulary)
        self.posts = dict(posts or {})

    def post(self, bot):
        """The menu and order rules of this penguin's own counter, or nothing."""
        return self.posts.get(bot.room, ())

    def route(self, message):
        return route(message, self.vocabulary)

    async def _count(self, result, seconds):
        if self.metrics is not None:
            await self.metrics.add(metrics_mod.RAG_RETRIEVALS, labels={'result': result})
            await self.metrics.add(metrics_mod.RAG_SECONDS, seconds)

    async def retrieve(self, query):
        started = time.monotonic()
        try:
            scored = await asyncio.wait_for(
                self.store.asimilarity_search_with_score(str(query)[:300], k=self.top_k), self.timeout)
        except asyncio.TimeoutError:
            await self._count('timeout', time.monotonic() - started)
            return []
        except asyncio.CancelledError:
            raise
        except Exception as error:  # sidecar, database or shape failure: answer without RAG
            logger.info('knowledge retrieval failed (%s)', type(error).__name__)
            await self._count('error', time.monotonic() - started)
            return []
        documents = [doc for doc, score in scored if score >= self.min_score]
        await self._count('hit' if documents else 'miss', time.monotonic() - started)
        return documents
