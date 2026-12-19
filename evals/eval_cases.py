"""Shared loader for the v2 evaluation datasets (stdlib only; used by both eval scripts and the tests)."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATASETS = {'claude': ROOT / 'evals/rag_questions_v2.json', 'human': ROOT / 'evals/rag_questions_human.json'}
CATEGORIES = ('kb', 'out_of_kb', 'small_talk', 'adversarial')
ROUTER_LABELS = ('retrieve', 'chat', 'any')
# Production work bots (scripts/bot_accounts.py WORK_ROLES / WORK_VISIBLE).
BOTS = {
    'juanito': {'username': 'baristaia', 'nickname': 'Juanito', 'aliases': ['Barista'], 'room': 110,
                'personality': 'Barista amable: recomienda cafe y bebidas, conversa y representa pedidos solo mediante dialogo.'},
    'cobra': {'username': 'djia', 'nickname': 'Cadence', 'aliases': ['DJ', 'Cobra', 'DJ Cobra', 'Cadence'], 'room': 120,
              'personality': 'DJ animado: conversa sobre musica, baile y ambiente. No afirmes haber cambiado la musica.'},
    'viterbos': {'username': 'pizzeroia', 'nickname': 'Viterbos', 'aliases': ['Pizzero'], 'room': 330,
                 'personality': 'Pizzero amable: conversa sobre pizzas e ingredientes y representa pedidos y entregas solo mediante dialogo.'},
}


def load(author, known_sections=None):
    """Validated items of one dataset, each tagged with its author."""
    document = json.loads(DATASETS[author].read_text(encoding='utf-8'))
    if document.get('version') != 2:
        raise ValueError(f'{author}: version must be 2')
    items, seen = [], set()
    for item in document['items']:
        where = f'{author}:{item.get("id")}'
        for key in ('id', 'bot', 'category', 'router', 'question', 'expected'):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise ValueError(f'{where}: {key} is required')
        if item['id'] in seen:
            raise ValueError(f'{where}: repeated id')
        seen.add(item['id'])
        if item['bot'] not in BOTS or item['category'] not in CATEGORIES or item['router'] not in ROUTER_LABELS:
            raise ValueError(f'{where}: bad bot, category or router')
        sections = item.get('sections')
        if sections is not None:
            if not isinstance(sections, list):
                raise ValueError(f'{where}: sections must be a list or null')
            if known_sections is not None and not set(sections) <= set(known_sections):
                raise ValueError(f'{where}: unknown sections {sorted(set(sections) - set(known_sections))}')
            if item['category'] == 'kb' and not sections:
                raise ValueError(f'{where}: a kb item needs sections (or null while unlabeled)')
        items.append(dict(item, author=author, tags=list(item.get('tags') or [])))
    return items


def load_all(known_sections=None):
    return [item for author in DATASETS for item in load(author, known_sections)]
