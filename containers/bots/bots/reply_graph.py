"""One human-addressed reply as a LangGraph ``StateGraph``.

    START -> classify -+-> ai_answer ----------------------------------> END
                       +-> price_joke ---------------------------------> END
                       +-> local ---------------------------------------> END
                       +-> retrieve -> generate -+-> validate ----------> END
                       +-------------> generate -+-> fallback ----------> END
                                         ^       |
                                         +-tools-+   (at most once, Claude only)

* ``classify`` is local: the honesty answer («¿eres un bot?») and model-off turns
  never reach the provider, and neither does a price question (``easter_eggs.py``); a game question goes to ``retrieve``, small talk does not.
* ``retrieve`` adds at most ``top_k`` knowledge chunks and never fails the turn.
* ``generate`` calls the provider through ``ProviderChatModel``; a ``ProviderError``
  (spend refusal, timeout, 4xx/5xx after retries) routes to ``fallback``.
* ``tools`` runs the read-only lookups the model asked for (``tools.py``) and goes back
  to ``generate``, which must then answer: one round, two completions at most.
* ``validate`` parses the closed ``{"say","do"}`` JSON and applies the same
  sanitize -> output filter -> length cap as every other line. A price, time or number
  that was in none of the data the model got becomes a local «no lo se» (``grounding.py``).

What stays outside, on purpose: the reply gate and the room queue (the director
decides *whether* and *who* answers before a graph runs, and owns typing delays and
publishing), and conversation memory (``ConversationMemory`` keeps its eight-turn,
ten-minute, per-speaker limits; a LangGraph checkpointer would keep every thread
forever unless re-implemented). The graph runs inside the director's worker task
with ``ainvoke``, so the AS2 packet readers never wait on it.

The compiled graph is shared by every bot; the bot's ``Brain`` travels in
``config["configurable"]["brain"]``.
"""
import re
from typing import Any, Optional, TypedDict

from langchain_core.messages import ToolMessage, convert_to_messages
from langgraph.graph import END, START, StateGraph

from . import metrics as metrics_mod
from . import easter_eggs, grounding, text
from . import tools as tools_mod
from .provider import ProviderError, SimulatedProvider
from .retrieval import ROUTE_KNOWLEDGE

ROUTE_AI = 'ai_question'
ROUTE_PRICE = 'price_joke'
ROUTE_LOCAL = 'local'
ROUTE_CHAT = 'chat'
ROUTE_FALLBACK = 'fallback'


class ReplyState(TypedDict, total=False):
    sender_id: int
    message: str
    greeting: bool
    group: bool
    heard: tuple
    priority: str
    model: bool
    route: str
    documents: list
    transcript: list  # LangChain messages of a turn that used tools
    offered: tuple    # names of the tools offered in the first round
    evidence: str     # everything the model was given except the fixed rules
    raw: Optional[str]
    error: Optional[str]
    answer: Any  # brain.Answer


def _brain(config):
    return config['configurable']['brain']


async def _count(brain, route):
    await brain.session.metrics.add(metrics_mod.GRAPH_ROUTES, labels={'route': route})


async def classify(state, config):
    from .brain import asks_about_ai
    brain = _brain(config)
    if asks_about_ai(state['message']) and not state.get('greeting'):
        route = ROUTE_AI
    elif easter_eggs.asks_price(state['message']) and not state.get('greeting'):
        route = ROUTE_PRICE
    elif not state.get('model', True):
        route = ROUTE_LOCAL
    elif (brain.retriever is not None and not state.get('greeting')
          and brain.retriever.route(state['message']) == ROUTE_KNOWLEDGE):
        route = ROUTE_KNOWLEDGE
    else:
        route = ROUTE_CHAT
    await _count(brain, route)
    return {'route': route, 'documents': []}


async def ai_answer(state, config):
    brain = _brain(config)
    english = bool(re.search(r'\b(?:are you|are u|you are|am i talking to)\b', text.fold(state['message'])))
    phrase = (f'Yes, I am AI. Here I am {brain.bot.nickname}.' if english
              else f'Si, soy una IA. Aqui soy {brain.bot.nickname}.')
    if len(phrase) > brain.maximum:
        phrase = ('Yes, I am an AI playing with you.' if english
                  else 'Si, soy una IA que juega contigo en la isla.')
    return {'answer': await brain.safe(phrase)}


async def price_joke(state, config):
    brain = _brain(config)
    return {'answer': await brain.safe(easter_eggs.price_line(state['message'], brain.rng, state.get('heard', ())))}


async def local(state, config):
    brain = _brain(config)
    return {'answer': await brain.safe(brain.local_line(state.get('greeting', False)))}


async def retrieve(state, config):
    return {'documents': await _brain(config).retriever.retrieve(state['message'])}


async def generate(state, config):
    brain = _brain(config)
    documents, transcript = state.get('documents', ()), state.get('transcript')
    model = brain.chat_model()
    if transcript:  # the lookups are in: answer now
        model = model.bind_tools([spec for spec in tools_mod.SPECS if spec['name'] in state['offered']],
                                 answer_now=True)
        messages, offered = transcript, state['offered']
    else:
        specs = () if state.get('greeting') else tools_mod.available(brain, documents)
        messages = convert_to_messages(brain.messages(
            state['sender_id'], state['message'], greeting=state.get('greeting', False),
            group=state.get('group', False), heard=state.get('heard', ()), knowledge=documents,
            tools=bool(specs)))
        offered = tuple(spec['name'] for spec in specs)
        if specs:
            model = model.bind_tools(specs)
    try:
        result = await model.ainvoke(messages, priority=state['priority'])
    except ProviderError as error:
        return {'raw': None, 'error': error.kind}
    if result.tool_calls:
        if transcript:
            return {'raw': None, 'error': 'empty'}  # it had to answer and asked again
        return {'raw': None, 'error': None, 'offered': offered, 'transcript': [*messages, result]}
    # Rules carry their own numbers (54 characters, 8 words); they are not facts.
    evidence = '\n'.join(str(message.content) for message in messages[1:]).replace(
        f'"max_caracteres": {brain.maximum}', '')
    return {'raw': result.content, 'error': None, 'evidence': evidence}


def after_generate(state):
    if state.get('error'):
        return ROUTE_FALLBACK
    return 'tools' if state.get('raw') is None else 'validate'


async def run_tools(state, config):
    brain, results = _brain(config), []
    for position, call in enumerate(state['transcript'][-1].tool_calls):
        offered = state['offered'] if position < tools_mod.MAX_CALLS else ()
        content, label = await tools_mod.run(brain, call['name'], call['args'], offered)
        name = call['name'] if call['name'] in state['offered'] else 'unknown'
        await brain.session.metrics.add(metrics_mod.TOOL_CALLS, labels={'tool': name, 'result': label})
        results.append(ToolMessage(content=content, tool_call_id=call['id']))
    return {'transcript': [*state['transcript'], *results]}


async def validate(state, config):
    from .brain import parse_reply
    brain = _brain(config)
    if isinstance(brain.session.provider, SimulatedProvider):
        # Simulated mode never publishes canned provider text as if a model wrote it.
        return {'answer': await brain.safe(brain.local_line(state.get('greeting', False)))}
    say, action = parse_reply(state['raw'], allow_travel=brain.session.travel is not None)
    if grounding.unsupported_number(say, state.get('evidence', '')):
        await brain.session.metrics.output_filtered('unsupported_number')
        return {'answer': await brain.safe(grounding.unknown_line(state['message'], brain.rng))}
    return {'answer': await brain.safe(say, action, 'llm')}


async def fallback(state, config):
    brain = _brain(config)
    await _count(brain, ROUTE_FALLBACK)
    await brain.session.metrics.fallback_used(brain.bot.index)
    return {'answer': await brain.safe(brain.local_line(state.get('greeting', False)))}


def build():
    graph = StateGraph(ReplyState)
    for name, node in (('classify', classify), ('ai_answer', ai_answer), ('price_joke', price_joke), ('local', local),
                       ('retrieve', retrieve), ('generate', generate), ('tools', run_tools), ('validate', validate),
                       ('fallback', fallback)):
        graph.add_node(name, node)
    graph.add_edge(START, 'classify')
    graph.add_conditional_edges('classify', lambda state: state['route'], {
        ROUTE_AI: 'ai_answer', ROUTE_PRICE: 'price_joke', ROUTE_LOCAL: 'local', ROUTE_KNOWLEDGE: 'retrieve', ROUTE_CHAT: 'generate'})
    graph.add_edge('retrieve', 'generate')
    graph.add_conditional_edges('generate', after_generate, {
        'validate': 'validate', 'tools': 'tools', ROUTE_FALLBACK: 'fallback'})
    graph.add_edge('tools', 'generate')
    for name in ('ai_answer', 'price_joke', 'local', 'validate', 'fallback'):
        graph.add_edge(name, END)
    return graph.compile()


REPLY_GRAPH = build()
