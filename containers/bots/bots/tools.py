"""Read-only tools a penguin may call before it answers a person (Claude only).

One round per reply: the model may ask, the code looks it up, and the next
completion must be the sentence. Nothing here writes, moves a penguin or
reaches the network beyond the RAG sidecar, and no tool ever returns anything
about a human player: ``ubicar_pinguino`` only matches the cast.
"""
import json

from . import text

KNOWLEDGE = 'buscar_conocimiento'
LOCATE = 'ubicar_pinguino'
MAX_CALLS = 2  # per round; the rest are answered with an error, without running

SPECS = (
    {'name': KNOWLEDGE,
     'description': 'Busca datos de la isla Glaciar: lugares, menus, eventos, horarios y como se juega. '
                    'Usala cuando el jugador pregunte un dato del juego que no aparezca ya en CONOCIMIENTO.',
     'input_schema': {'type': 'object', 'additionalProperties': False, 'required': ['consulta'],
                      'properties': {'consulta': {'type': 'string', 'description': 'Que dato buscar, en espanol'}}}},
    {'name': LOCATE,
     'description': 'Dice en que sala esta otro pinguino del elenco, si tu personaje lo conoce. '
                    'No sirve para ubicar jugadores.',
     'input_schema': {'type': 'object', 'additionalProperties': False, 'required': ['nombre'],
                      'properties': {'nombre': {'type': 'string', 'description': 'Nombre del pinguino'}}}},
)


def available(brain, documents=()):
    """Specs worth offering this turn. Knowledge already in the prompt is not offered again."""
    session = brain.session
    if not getattr(session, 'tools_enabled', False) or not getattr(session.provider, 'supports_tools', False):
        return ()
    return tuple(spec for spec in SPECS
                 if (spec['name'] == KNOWLEDGE and brain.retriever is not None and not documents)
                 or (spec['name'] == LOCATE and session.director is not None))


async def _knowledge(brain, arguments):
    documents = await brain.retriever.retrieve(arguments['consulta'][:300])
    return [{'tema': doc.metadata.get('section', ''), 'dato': doc.page_content} for doc in documents]


async def _locate(brain, arguments):
    return brain.session.director.locate(brain.session, arguments['nombre'][:60])


_RUN = {KNOWLEDGE: (_knowledge, 'consulta'), LOCATE: (_locate, 'nombre')}


async def run(brain, name, arguments, offered):
    """(JSON text for the model, result label). Bad calls are answered, never raised."""
    if name not in offered:
        return json.dumps({'error': 'herramienta no disponible'}), 'denied'
    handler, field = _RUN[name]
    if not isinstance(arguments, dict) or not isinstance(arguments.get(field), str) or not text.fold(arguments[field]).strip():
        return json.dumps({'error': f'falta {field}'}), 'invalid'
    result = await handler(brain, arguments)
    if not result:
        return json.dumps({'resultado': 'sin datos; no inventes'}), 'empty'
    return json.dumps({'resultado': result}, ensure_ascii=False), 'ok'
