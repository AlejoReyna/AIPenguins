"""Knowledge base corpus: markdown files split into one chunk per ``## `` section.

Standard library only: the image build runs this module in the embedding stage,
before any of the bot's dependencies exist. A chunk is data for the prompt, never
an instruction, and its id is stable while its text is unchanged, so re-syncing the
vector store only touches chunks that actually changed.
"""
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

INDEX_VERSION = 1
MAX_CHUNK_CHARS = 800
# Files that describe the corpus instead of belonging to it.
_SKIPPED = frozenset({'README.md'})


@dataclass(frozen=True)
class Chunk:
    id: str
    source: str
    section: str
    text: str

    def embedding_text(self):
        """What gets embedded: the section title carries most of the topic."""
        return f'{self.section}\n{self.text}'


def _clean(lines):
    return ' '.join(' '.join(lines).split())


def parse_markdown(source, document):
    """Yield one chunk per ``## `` heading; text before the first heading is ignored."""
    chunks, section, body = [], None, []

    def flush():
        if section and _clean(body):
            text = _clean(body)
            if len(text) > MAX_CHUNK_CHARS:
                raise ValueError(f'{source}: section {section!r} exceeds {MAX_CHUNK_CHARS} characters')
            digest = hashlib.sha256(f'{source}\n{section}\n{text}'.encode()).hexdigest()[:16]
            chunks.append(Chunk(digest, source, section, text))

    for line in document.splitlines():
        if line.startswith('## '):
            flush()
            section, body = line[3:].strip(), []
        elif line.startswith('# '):
            continue
        elif section is not None:
            body.append(line)
    flush()
    return chunks


def load_corpus(directory):
    """All chunks under ``directory``, in a stable order."""
    directory = Path(directory)
    chunks = []
    for path in sorted(directory.glob('*.md')):
        if path.name in _SKIPPED:
            continue
        chunks.extend(parse_markdown(path.name, path.read_text(encoding='utf-8')))
    ids = [chunk.id for chunk in chunks]
    if len(ids) != len(set(ids)):
        raise ValueError('duplicate knowledge sections')
    return chunks


def corpus_hash(chunks):
    """Changes whenever any chunk is added, removed or edited."""
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk.id.encode() + b'\n')
    return digest.hexdigest()


def load_index(path):
    """Read the build-time index: chunk texts plus their precomputed vectors."""
    document = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(document, dict) or document.get('version') != INDEX_VERSION:
        raise ValueError('unsupported knowledge index version')
    dim = document.get('dim')
    if type(dim) is not int or dim < 1:
        raise ValueError('knowledge index has no valid dimension')
    entries = document.get('chunks')
    if not isinstance(entries, list) or not entries:
        raise ValueError('knowledge index has no chunks')
    for entry in entries:
        vector = entry.get('vector') if isinstance(entry, dict) else None
        if not isinstance(vector, list) or len(vector) != dim:
            raise ValueError('knowledge index vector has the wrong dimension')
    return document
