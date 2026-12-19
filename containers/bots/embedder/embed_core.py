"""Local sentence embeddings with fastembed (ONNX Runtime, ARM64 wheels).

Shared by the embedding sidecar (query vectors at runtime) and the image build
(corpus vectors, computed once). Both sides must use the same model file, so the
model's SHA-256 travels with every vector set and the bots refuse a mismatch.
Nothing here reaches the network after ``--download`` has cached the model.
"""
import hashlib
import math
import os
import sys
from pathlib import Path

MODEL = os.environ.get('EMBEDDER_MODEL', 'sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2')
CACHE = os.environ.get('EMBEDDER_CACHE', '/opt/models')
MAX_TEXT_CHARS = 512


def _normalize(vector):
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [round(float(x) / norm, 6) for x in vector]


class Embedder:
    def __init__(self, model=MODEL, cache=CACHE, threads=1):
        from fastembed import TextEmbedding  # deferred: --help must not need it
        self.model = model
        self._engine = TextEmbedding(model, cache_dir=cache, threads=threads)
        onnx = sorted(Path(cache).rglob('*.onnx'))
        if not onnx:
            raise RuntimeError('embedding model file not found in cache')
        self.model_sha256 = hashlib.sha256(onnx[0].read_bytes()).hexdigest()
        self.dim = len(self.embed(['dim'])[0])

    def embed(self, texts):
        clipped = [str(text)[:MAX_TEXT_CHARS] for text in texts]
        return [_normalize(vector.tolist()) for vector in self._engine.embed(clipped, batch_size=8)]

    def describe(self):
        return {'model': self.model, 'model_sha256': self.model_sha256, 'dim': self.dim}


if __name__ == '__main__':
    if sys.argv[1:] == ['--download']:
        print(Embedder().describe())
    else:
        raise SystemExit('usage: embed_core.py --download')
