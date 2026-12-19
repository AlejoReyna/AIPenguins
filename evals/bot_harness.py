"""The production reply path for evals: the three work bots behind the real LangGraph graph.

No game server and no network besides the provider passed in: sessions are wired the
way tests/test_brain.py does it. Each case goes through ``reply_graph.REPLY_GRAPH``
exactly like ``Brain.reply`` (classify -> retrieve -> generate -> validate/fallback),
so routing, the knowledge block, the bot's FICHA, ``parse_reply`` and the output
filter are the ones the bots use.
"""
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bots import reply_graph, spend
from bots.config import build_config
from bots.manager import BotManager
from bots.metrics import Registry

import eval_cases

ROOT = Path(__file__).resolve().parents[1]
PLAYER_ID, PLAYER_NAME = 999, 'Jugador'


def build(provider, retriever):
    document = {
        'bots': [{'username': spec['username'], 'password': 'synthetic-only', 'nickname': spec['nickname'],
                  'aliases': spec['aliases'], 'personality': spec['personality'], 'room': spec['room']}
                 for spec in eval_cases.BOTS.values()],
        'behavior': {'max_message_length': 54},
        'dialogue': {'enabled': True},
        'policy': {'player_cooldown': 0, 'bot_min_gap': 0, 'requests_per_minute': 1000},
    }
    manager = BotManager(build_config(document, {'BOTS_CAST_DIR': str(ROOT / 'containers/bots/cast')}), Registry())
    brains = {}
    for key, session in zip(eval_cases.BOTS, manager.sessions):
        session.player_id = 100 + session.index
        session.conn = SimpleNamespace(closed=False, close=AsyncMock())
        session.joined_room, session.room_id = True, session.bot.room
        session.behavior.stopped = False
        session.send_chat, session.send_frame, session.send_action = AsyncMock(), AsyncMock(), AsyncMock()
        session.provider = provider
        session.retriever = retriever
        session.roster.update({PLAYER_ID: PLAYER_NAME})
        brains[key] = manager.director.brains[session.index]
    return manager, brains


async def run_case(brain, question):
    state = await reply_graph.REPLY_GRAPH.ainvoke(
        {'sender_id': PLAYER_ID, 'message': question, 'greeting': False, 'group': False, 'heard': (),
         'priority': spend.P0, 'model': True},
        config={'configurable': {'brain': brain}})
    answer = state['answer']
    return {'route': state['route'], 'documents': state.get('documents') or [], 'raw': state.get('raw'),
            'error': state.get('error'), 'say': answer.say, 'source': answer.source}


def persona(brain):
    return f'{brain.bot.nickname}: {brain.bot.personality}'


os.environ.setdefault('LANGSMITH_TRACING', 'false')
