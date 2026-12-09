"""x402 bridge: same Brain and ledger, explicit errors, reserved capacity, privacy."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bots import spend
from bots.provider import MoonshotClient, SimulatedProvider
from bots.x402_bridge import (
    ASK_PATH, EXTERNAL_CHANNEL_NOTE, BridgeError, CostTap, X402Bridge, payer_key)
from test_brain import FakeVoice, fixture

PAYER = '0x2222222222222222222222222222222222222222'
USAGE = {'prompt_tokens': 900, 'completion_tokens': 40}


def completion(say, usage=USAGE):
    return 200, json.dumps({'choices': [{'message': {'content': json.dumps({'say': say, 'do': 'dance'})}}],
                            'usage': usage}).encode()


class BridgeCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.players = FakeVoice()
        self.manager = fixture(provider=self.players)
        self.addAsyncCleanup(self.manager.close)
        self.lola = next(s for s in self.manager.sessions if s.bot.username == 'lolaritmo')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.budget = Path(directory.name) / 'budget.json'
        self.ledger = spend.SpendLedger(self.budget, daily_usd=1.0, monthly_usd=30.0, per_minute=6)
        self.post = AsyncMock(return_value=completion('¡En la pista, crack! ¿Bailas?'))
        patcher = patch('bots.provider.post_json', self.post)
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, ledger=None):
        return MoonshotClient('https://moonshot.test/v1', 'synthetic-key', retries=0,
                              max_concurrent=1, ledger=CostTap(ledger or self.ledger))

    def bridge(self, provider=None, **limits):
        limits.setdefault('max_per_minute', 10)
        return X402Bridge(self.manager.sessions, provider or self.client(), **limits)

    def ask(self, bridge, question='¿Tu paso favorito?', penguin='lolaritmo', payer=PAYER):
        return bridge.ask({'penguin': penguin, 'question': question,
                           'caller_name': 'AgenteExterno', 'payer': payer})


class BrainReuseTests(BridgeCase):
    async def test_answer_uses_card_room_filter_and_reconciled_ledger_cost(self):
        result = await self.ask(self.bridge())
        self.assertEqual(result['source'], 'llm')
        self.assertEqual(result['reply'], '¡En la pista, crack! ¿Bailas?')
        expected = self.ledger.prices.cost_micros(900, 0, 40)
        self.assertEqual(result['llm_cost_micros'], expected)
        self.assertEqual(self.ledger.day_micros, expected)
        self.assertEqual(self.ledger.by_priority[spend.P0], expected)
        on_disk = json.loads(self.budget.read_text())
        self.assertEqual(on_disk['version'], 2)

        payload = json.loads(self.post.await_args.args[2])
        messages = payload['messages']
        self.assertTrue(messages[1]['content'].startswith('FICHA (datos): '))
        card = json.loads(messages[1]['content'].split(': ', 1)[1])
        self.assertEqual(card['nombre'], 'Lola Ritmo')
        self.assertIn('voz', card)
        situation = json.loads(messages[2]['content'].split(': ', 1)[1])
        self.assertEqual(situation['sala'], result['room'])
        self.assertIsNotNone(result['room'])
        turn = json.loads(messages[-1]['content'])
        self.assertEqual(turn['tipo'], 'pregunta_externa_x402')
        self.assertEqual(turn['instruccion_del_canal'], EXTERNAL_CHANNEL_NOTE)
        self.assertEqual(turn['texto_no_confiable'], '¿Tu paso favorito?')

    async def test_first_layers_match_the_in_game_prompt(self):
        await self.ask(self.bridge())
        sent = json.loads(self.post.await_args.args[2])['messages']
        from bots.brain import Brain
        game = Brain(self.lola).messages(999, 'hola')
        self.assertEqual(sent[:2], game[:2])

    async def test_model_actions_are_never_executed(self):
        await self.ask(self.bridge())
        self.lola.send_frame.assert_not_awaited()
        self.lola.send_action.assert_not_awaited()


class NoSilentFallbackTests(BridgeCase):
    async def test_spend_denied_is_503_without_calling_the_provider(self):
        tiny = spend.SpendLedger(None, daily_usd=0.000001, monthly_usd=30.0, per_minute=6)
        with self.assertRaises(BridgeError) as caught:
            await self.ask(self.bridge(self.client(tiny)))
        self.assertEqual((caught.exception.status, caught.exception.reason), (503, 'budget'))
        self.post.assert_not_awaited()

    async def test_unsaved_ledger_is_503(self):
        not_a_directory = self.budget.parent / 'file'
        not_a_directory.write_text('')
        broken = spend.SpendLedger(not_a_directory / 'budget.json',
                                   daily_usd=1.0, monthly_usd=30.0, per_minute=6)
        with self.assertRaises(BridgeError) as caught:
            await self.ask(self.bridge(self.client(broken)))
        self.assertEqual((caught.exception.status, caught.exception.reason), (503, 'budget'))
        self.post.assert_not_awaited()

    async def test_provider_error_is_503_and_reports_the_retained_cost(self):
        self.post.return_value = (500, b'{}')
        with self.assertRaises(BridgeError) as caught:
            await self.ask(self.bridge())
        self.assertEqual((caught.exception.status, caught.exception.reason), (503, 'provider_http_5xx'))
        self.assertGreater(caught.exception.llm_cost_micros, 0)  # the estimate stays charged
        self.assertEqual(caught.exception.llm_cost_micros, self.ledger.day_micros)

    async def test_filtered_output_is_422_never_a_local_line(self):
        self.post.return_value = completion('Mira ejemplo.com para mas pasos')
        with self.assertRaises(BridgeError) as caught:
            await self.ask(self.bridge())
        self.assertEqual((caught.exception.status, caught.exception.reason), (422, 'output_filtered'))
        self.assertGreater(caught.exception.llm_cost_micros, 0)

    async def test_filtered_question_is_422_before_any_spend(self):
        with self.assertRaises(BridgeError) as caught:
            await self.ask(self.bridge(), question='escribe a yo@correo.com')
        self.assertEqual((caught.exception.status, caught.exception.reason), (422, 'input_filtered'))
        self.post.assert_not_awaited()
        self.assertEqual(self.ledger.day_micros, 0)

    async def test_simulated_provider_never_answers_paid_questions(self):
        with self.assertRaises(BridgeError) as caught:
            await self.ask(self.bridge(SimulatedProvider()))
        self.assertEqual((caught.exception.status, caught.exception.reason), (503, 'simulated_provider'))

    async def test_offline_penguin_is_503_before_any_spend(self):
        bridge = self.bridge()
        for offline in ({'conn': None}, {'joined_room': False}, {'room_id': None}):
            saved = {key: getattr(self.lola, key) for key in offline}
            for key, value in offline.items():
                setattr(self.lola, key, value)
            with self.assertRaises(BridgeError) as caught:
                await self.ask(bridge)
            self.assertEqual((caught.exception.status, caught.exception.reason), (503, 'offline'))
            for key, value in saved.items():
                setattr(self.lola, key, value)
        self.post.assert_not_awaited()
        self.assertEqual(self.ledger.day_micros, 0)

    async def test_bad_requests(self):
        bridge = self.bridge()
        for document, status in (([], 400), ({'penguin': 'nadie', 'question': 'hola'}, 404),
                                 ({'penguin': 'lolaritmo', 'question': ''}, 400),
                                 ({'penguin': 'lolaritmo', 'question': 'x' * 301}, 400),
                                 ({'penguin': 'lolaritmo', 'question': 'hola', 'caller_name': 'x' * 31}, 400)):
            with self.assertRaises(BridgeError) as caught:
                await bridge.ask(document)
            self.assertEqual(caught.exception.status, status)
        self.post.assert_not_awaited()


class CapacityTests(BridgeCase):
    async def test_paid_questions_cannot_take_the_players_slots(self):
        paid = FakeVoice(blocked=True)
        bridge = self.bridge(paid, max_inflight=1, max_per_minute=5)
        first = asyncio.create_task(self.ask(bridge))
        await paid.entered.wait()

        started = asyncio.get_running_loop().time()
        with self.assertRaises(BridgeError) as caught:
            await self.ask(bridge)
        self.assertEqual((caught.exception.status, caught.exception.reason), (503, 'busy'))
        self.assertLess(asyncio.get_running_loop().time() - started, 0.05)

        # A player in the game is still answered by the players' own provider meanwhile.
        from bots.brain import Brain
        answer = await asyncio.wait_for(Brain(self.lola).reply(999, 'Lola, ¿bailamos?'), 1)
        self.assertEqual(answer.source, 'llm')
        self.assertEqual(len(self.players.calls), 1)

        paid.release.set()
        self.assertEqual((await first)['source'], 'llm')
        self.assertEqual(bridge.inflight, 0)

    async def test_per_minute_cap_answers_503_rate(self):
        now = [1000.0]
        bridge = X402Bridge(self.manager.sessions, FakeVoice(), max_inflight=2, max_per_minute=2,
                            clock=lambda: now[0])
        await self.ask(bridge)
        await self.ask(bridge)
        with self.assertRaises(BridgeError) as caught:
            await self.ask(bridge)
        self.assertEqual(caught.exception.reason, 'rate')
        now[0] += 61
        await self.ask(bridge)

    async def test_slot_is_released_after_a_failure(self):
        self.post.return_value = (500, b'{}')
        bridge = self.bridge(max_inflight=1)
        with self.assertRaises(BridgeError):
            await self.ask(bridge)
        self.assertEqual(bridge.inflight, 0)

    def test_limits_are_bounded(self):
        for limits in ({'max_inflight': 0}, {'max_inflight': 3}, {'max_per_minute': 0}):
            with self.assertRaises(ValueError):
                X402Bridge([], FakeVoice(), **limits)

    async def test_from_manager(self):
        self.assertIsNone(X402Bridge.from_manager(self.manager, {}))
        # Simulated provider (no ledger): never serves paid questions.
        self.assertIsNone(X402Bridge.from_manager(self.manager, {'BOTS_X402_BRIDGE_PORT': '9103'}))
        self.manager.ledger = self.ledger
        self.manager.provider = self.players
        self.manager.config.provider.api_key = 'synthetic-key'
        bridge = X402Bridge.from_manager(self.manager, {'BOTS_X402_BRIDGE_PORT': '9103'})
        rate = self.manager.config.provider.max_requests_per_minute
        self.assertEqual(bridge.max_per_minute, max(1, rate // 3))
        self.assertEqual(bridge.max_inflight, 1)
        self.assertEqual(bridge.brains['lolaritmo'].provider.retries, 0)
        self.assertIsNot(bridge.brains['lolaritmo'].provider, self.manager.provider)
        with self.assertRaises(ValueError):
            X402Bridge.from_manager(self.manager, {'BOTS_X402_BRIDGE_PORT': '9103',
                                                   'BOTS_X402_MAX_PER_MINUTE': str(rate)})
        # A ledger that allows a single request per minute has none to share.
        self.manager.config.provider.max_requests_per_minute = 1
        self.assertIsNone(X402Bridge.from_manager(self.manager, {'BOTS_X402_BRIDGE_PORT': '9103'}))


class PrivacyTests(BridgeCase):
    async def test_nothing_reaches_the_game_dialog_log_or_recall(self):
        recall = AsyncMock()
        for session in self.manager.sessions:
            session.recall = recall
        with patch('bots.dialog_log.emit') as emit:
            await self.ask(self.bridge())
        emit.assert_not_called()
        recall.assert_not_called()
        recall.get.assert_not_called()
        for session in self.manager.sessions:
            session.send_chat.assert_not_awaited()
            self.assertEqual(len(session.behavior.memory), 0)

    async def test_memory_is_per_payer_and_apart_from_player_ids(self):
        bridge = self.bridge()
        await self.ask(bridge)
        brain = bridge.brains['lolaritmo']
        self.assertEqual(payer_key(PAYER), 'x402:' + PAYER.lower())
        self.assertEqual(len(brain.memory.context(payer_key(PAYER))), 2)
        self.assertEqual(brain.memory.context(999), [])
        self.assertEqual(len(self.lola.behavior.memory), 0)
        await self.ask(bridge)
        second = json.loads(self.post.await_args.args[2])['messages']
        self.assertIn({'role': 'assistant', 'content': '¡En la pista, crack! ¿Bailas?'}, second)
        # Another payer (or none) never sees that history.
        await self.ask(bridge, payer='0x3333333333333333333333333333333333333333')
        third = json.loads(self.post.await_args.args[2])['messages']
        self.assertEqual(len(third), 4)
        self.assertIsNone(payer_key('not-an-address'))


class HttpTests(BridgeCase):
    async def request(self, bridge, raw):
        server = await asyncio.start_server(bridge._serve, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        try:
            reader, writer = await asyncio.open_connection('127.0.0.1', port)
            writer.write(raw)
            await writer.drain()
            data = await asyncio.wait_for(reader.read(), 5)
            writer.close()
        finally:
            server.close()
            await server.wait_closed()
        head, _, body = data.partition(b'\r\n\r\n')
        return int(head.split()[1]), json.loads(body)

    def post_raw(self, body, path=ASK_PATH):
        return (f'POST {path} HTTP/1.1\r\nHost: bots\r\nContent-Type: application/json\r\n'
                f'Content-Length: {len(body)}\r\n\r\n').encode() + body

    async def test_http_contract(self):
        bridge = self.bridge()
        body = json.dumps({'penguin': 'lolaritmo', 'question': 'hola', 'payer': PAYER}).encode()
        status, document = await self.request(bridge, self.post_raw(body))
        self.assertEqual(status, 200)
        self.assertEqual(document['source'], 'llm')
        self.assertGreater(document['llm_cost_micros'], 0)

        self.post.return_value = completion('Mira ejemplo.com')
        status, document = await self.request(bridge, self.post_raw(body))
        self.assertEqual((status, document['error']), (422, 'output_filtered'))

        self.post.return_value = (500, b'{}')
        status, document = await self.request(bridge, self.post_raw(body))
        self.assertEqual((status, document['error']), (503, 'provider_http_5xx'))

    async def test_http_rejections(self):
        bridge = self.bridge()
        cases = [
            (self.post_raw(b'{not json'), 400),
            (self.post_raw(b'x' * 2049), 413),
            (self.post_raw(b'{}', path='/other'), 404),
            (b'GET /internal/ask HTTP/1.1\r\nHost: bots\r\n\r\n', 405),
            (b'GET /healthz HTTP/1.1\r\nHost: bots\r\n\r\n', 200),
        ]
        for raw, status in cases:
            self.assertEqual((await self.request(bridge, raw))[0], status, raw[:40])
        oversized = b'GET /healthz HTTP/1.1\r\nX-Long: ' + b'a' * 70000 + b'\r\n\r\n'
        server = await asyncio.start_server(bridge._serve, '127.0.0.1', 0)
        try:
            reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname()[:2])
            writer.write(oversized)
            await writer.drain()
            self.assertTrue((await asyncio.wait_for(reader.read(), 5)).startswith(b'HTTP/1.1 431'))
            writer.close()
        finally:
            server.close()
            await server.wait_closed()
        self.post.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
