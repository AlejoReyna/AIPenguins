"""Query embeddings for retrieval, as a LangChain ``Embeddings``.

The corpus is embedded at image build time; at runtime only the player's question
is embedded, by the loopback sidecar in the same pod (see ``embedder/``). Moonshot
publishes no embeddings endpoint, and a paid embedding API would spend balance on
every question, so vectors never leave the pod.

Every response names the model file's SHA-256: a sidecar running a different model
than the one that built the index would return vectors from another space, so the
client refuses them instead of retrieving nonsense.
"""
import asyncio
import json
import urllib.request
from urllib.parse import urlsplit

from langchain_core.embeddings import Embeddings

from .http_client import post_json

MAX_QUERY_CHARS = 300


class EmbeddingError(Exception):
    """The sidecar was unreachable, slow, malformed or on the wrong model."""


def _loopback(url):
    parts = urlsplit(url)
    if parts.scheme != 'http' or parts.hostname not in ('127.0.0.1', 'localhost', '::1'):
        raise ValueError('the embedding sidecar must be a loopback http:// URL')
    return url.rstrip('/')


class SidecarEmbeddings(Embeddings):
    """Embeddings served by the in-pod sidecar; no credentials, no egress."""

    def __init__(self, base_url, model_sha256, dim, timeout=1.5):
        self.base_url = _loopback(base_url)
        self.model_sha256 = str(model_sha256)
        self.dim = int(dim)
        self.timeout = float(timeout)

    def _vectors(self, status, body, count):
        if status != 200:
            raise EmbeddingError(f'sidecar status {status}')
        try:
            document = json.loads(body)
            vectors = document['vectors']
            model = document['model_sha256']
        except (ValueError, KeyError, TypeError):
            raise EmbeddingError('malformed sidecar response') from None
        if model != self.model_sha256:
            raise EmbeddingError('sidecar model differs from the index model')
        if (not isinstance(vectors, list) or len(vectors) != count
                or any(not isinstance(v, list) or len(v) != self.dim for v in vectors)):
            raise EmbeddingError('sidecar returned vectors of the wrong shape')
        return [[float(x) for x in vector] for vector in vectors]

    @staticmethod
    def _body(texts):
        return json.dumps({'texts': [str(t)[:MAX_QUERY_CHARS] for t in texts]}).encode()

    async def aembed_documents(self, texts):
        try:
            status, body = await asyncio.wait_for(
                post_json(self.base_url + '/embed', 'none', self._body(texts)), self.timeout)
        except asyncio.TimeoutError:
            raise EmbeddingError('sidecar timeout') from None
        except (OSError, ValueError, asyncio.IncompleteReadError) as error:
            raise EmbeddingError(f'sidecar unreachable ({type(error).__name__})') from None
        return self._vectors(status, body, len(texts))

    async def aembed_query(self, text):
        return (await self.aembed_documents([text]))[0]

    # Synchronous forms, for scripts and evals; the service only uses the async ones.
    def embed_documents(self, texts):
        request = urllib.request.Request(self.base_url + '/embed', data=self._body(texts),
                                         headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310 (loopback only)
                return self._vectors(response.status, response.read(), len(texts))
        except OSError as error:
            raise EmbeddingError(f'sidecar unreachable ({type(error).__name__})') from None

    def embed_query(self, text):
        return self.embed_documents([text])[0]
