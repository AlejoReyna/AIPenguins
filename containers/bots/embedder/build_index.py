"""Build-time corpus embeddings: knowledge/*.md -> kb_index.json.

Runs in the image build's index stage, so the running bots only ever embed the
player's query. Usage: build_index.py <knowledge_dir> <output.json>
"""
import json
import sys

import knowledge
from embed_core import Embedder


def main(directory, output):
    chunks = knowledge.load_corpus(directory)
    embedder = Embedder()
    vectors = embedder.embed([chunk.embedding_text() for chunk in chunks])
    document = {
        'version': knowledge.INDEX_VERSION, **embedder.describe(),
        'corpus_sha256': knowledge.corpus_hash(chunks),
        'chunks': [{'id': c.id, 'source': c.source, 'section': c.section, 'text': c.text, 'vector': v}
                   for c, v in zip(chunks, vectors)],
    }
    with open(output, 'w', encoding='utf-8') as handle:
        json.dump(document, handle, ensure_ascii=False, separators=(',', ':'))
    print(f'indexed {len(chunks)} chunks, dim {embedder.dim}, corpus {document["corpus_sha256"][:12]}')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: build_index.py <knowledge_dir> <output.json>')
    main(sys.argv[1], sys.argv[2])
