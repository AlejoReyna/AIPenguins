"""The Claude client: wire format, usage accounting and provider selection.

A loopback server stands in for the Messages API and every key is synthetic.
"""
import json
import unittest

from bots.config import ConfigError, build_config
from bots.manager import BotManager
from bots.metrics import BotMetrics, Registry
from bots.provider import ClaudeClient, MoonshotClient, ProviderError, make_client
from bots.spend import SpendLedger
from support import config_document_world
from test_provider import FakeKimi

MESSAGES = [{'role': 'system', 'content': 'reglas'}, {'role': 'system', 'content': 'ficha'},
            {'role': 'assistant', 'content': 'linea vieja recortada'},
            {'role': 'user', 'content': 'hola'}, {'role': 'assistant', 'content': 'que tal'},
            {'role': 'system', 'content': 'nota'}, {'role': 'user', 'content': 'donde esta el cafe'}]


def body(reply='{"say":"Hola!","do":null}', **extra):
    return json.dumps({
        'type': 'message', 'role': 'assistant', 'stop_reason': 'end_turn',
        'content': [{'type': 'thinking', 'thinking': '', 'signature': 'x'}, {'type': 'text', 'text': reply}],
        'usage': {'input_tokens': 500, 'output_tokens': 20, 'cache_read_input_tokens': 100,
                  'cache_creation_input_tokens': 0},
        **extra}).encode()


class RecordingServer(FakeKimi):
    """FakeKimi with the raw request headers, which carry Claude's credential."""

    async def _serve(self, reader, writer):
        self.head = []
        readline = reader.readline

        async def record():
            line = await readline()
            self.head.append(line.decode().strip().lower())
            return line
        reader.readline = record
        await super()._serve(reader, writer)


class ClaudeClientTests(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.server = RecordingServer()
        self.server.responses = [(200, body())]
        await self.server.start()
        self.registry = Registry()

    async def asyncTearDown(self):
        await self.server.stop()

    def client(self, **overrides):
        settings = dict(retries=2, retry_wait=0.01, metrics=BotMetrics(self.registry))
        settings.update(overrides)
        return ClaudeClient(f'http://127.0.0.1:{self.server.port}/v1', 'synthetic-claude-key', **settings)

    async def test_request_follows_the_messages_api(self):
        reply, usage = await self.client().complete(MESSAGES)
        self.assertEqual(reply, '{"say":"Hola!","do":null}')
        self.assertEqual(usage, {'prompt_tokens': 600, 'completion_tokens': 20, 'cached_tokens': 100})
        method, path, authorization, payload = self.server.requests[0]
        self.assertEqual((method, path, authorization), ('POST', '/v1/messages', None))
        self.assertIn('x-api-key: synthetic-claude-key', self.server.head)
        self.assertIn('anthropic-version: 2023-06-01', self.server.head)
        self.assertEqual(payload['model'], 'claude-haiku-5-5')
        self.assertEqual(payload['max_tokens'], 120)
        self.assertEqual(payload['thinking'], {'type': 'disabled'})
        self.assertEqual([block['text'] for block in payload['system']], ['reglas', 'ficha', 'nota'])
        self.assertEqual([turn['role'] for turn in payload['messages']], ['user', 'assistant', 'user'])
        self.assertNotIn('temperature', payload)

    async def test_thinking_modes(self):
        await self.client(thinking='enabled').complete(MESSAGES)
        await self.client(thinking='auto').complete(MESSAGES)
        self.assertEqual(self.server.requests[0][3]['thinking'], {'type': 'adaptive'})
        self.assertNotIn('thinking', self.server.requests[1][3])

    async def test_fenced_json_is_unwrapped_for_scenes(self):
        self.server.responses = [(200, body('```json\n{"lines": []}\n```'))]
        reply, _usage = await self.client().complete(MESSAGES)
        self.assertEqual(json.loads(reply), {'lines': []})

    async def test_refusal_and_missing_text_become_empty_without_retry(self):
        for raw in (body(stop_reason='refusal'), body(content=[]), body(content=None), b'[]'):
            self.server.requests.clear()
            self.server.responses = [(200, raw)]
            with self.assertRaises(ProviderError) as caught:
                await self.client().complete(MESSAGES)
            self.assertEqual(caught.exception.kind, 'empty')
            self.assertEqual(len(self.server.requests), 1)

    async def test_overload_is_retried_and_a_bad_request_is_not(self):
        self.server.responses = [(529, b'{}'), (429, b'{}'), (200, body())]
        await self.client().complete(MESSAGES)
        self.assertEqual(len(self.server.requests), 3)
        self.server.requests.clear()
        self.server.responses = [(400, b'{"error":{"message":"credit balance is too low"}}')]
        with self.assertRaises(ProviderError) as caught:
            await self.client().complete(MESSAGES)
        self.assertEqual(caught.exception.kind, 'http_4xx')
        self.assertEqual(len(self.server.requests), 1)

    async def test_ledger_charges_haiku_prices(self):
        config = build_config(config_document_world(6112), {'BOTS_PROVIDER': 'anthropic'})
        ledger = SpendLedger(None, prices=config.provider.prices)
        await self.client(ledger=ledger).complete(MESSAGES)
        # 500 x 0.10 + 100 x 0.01 + 20 x 0.50 = 61 micro-USD
        self.assertEqual(ledger.day_micros, 61)

    async def test_unreadable_usage_keeps_the_estimate(self):
        self.server.responses = [(200, body(usage={'input_tokens': 'x'}))]
        ledger = SpendLedger(None)
        estimate = ledger.estimate_micros(MESSAGES, 120)
        await self.client(ledger=ledger).complete(MESSAGES)
        self.assertEqual(ledger.day_micros, estimate)

    def test_key_is_required(self):
        with self.assertRaises(ValueError):
            ClaudeClient('https://api.anthropic.com/v1', '')


class SelectionTests(unittest.TestCase):

    def document(self, **provider):
        document = config_document_world(6112, **{'provider.mode': 'api'})
        document['provider'].update(provider)
        return document

    def test_kimi_stays_the_default(self):
        config = build_config(self.document(), {'MOONSHOT_API_KEY': 'synthetic-kimi'})
        self.assertEqual(config.provider.name, 'moonshot')
        self.assertIsInstance(make_client(config.provider), MoonshotClient)
        self.assertEqual(config.provider.prices.as_dict()['output_per_m'], 4.0)

    def test_switching_never_carries_the_other_providers_settings(self):
        document = self.document(api_key='synthetic-kimi', base_url='https://api.moonshot.ai/v1',
                                 model='kimi-k2.6', prices={'output_per_m': 4.0}, timeout=15)
        with self.assertRaises(ConfigError):  # Kimi's key is not an acceptable Claude key
            build_config(document, {'BOTS_PROVIDER': 'anthropic', 'MOONSHOT_API_KEY': 'synthetic-kimi'})
        provider = build_config(document, {'BOTS_PROVIDER': 'anthropic',
                                           'ANTHROPIC_API_KEY': 'synthetic-claude'}).provider
        self.assertEqual((provider.name, provider.base_url, provider.model, provider.api_key),
                         ('anthropic', 'https://api.anthropic.com/v1', 'claude-haiku-5-5', 'synthetic-claude'))
        self.assertEqual(provider.prices.as_dict(),
                         {'input_per_m': 0.10, 'cached_input_per_m': 0.01, 'output_per_m': 0.50})
        self.assertEqual(provider.timeout, 15.0)  # settings that are not provider-specific stay

    def test_manager_builds_the_selected_client(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temp:
            config = build_config(self.document(), {
                'BOTS_PROVIDER': 'anthropic', 'ANTHROPIC_API_KEY': 'synthetic-claude',
                'BOTS_BUDGET_PATH': str(Path(temp) / 'budget.json')})
            self.assertIsInstance(BotManager(config, Registry()).provider, ClaudeClient)

    def test_unknown_provider_is_rejected(self):
        with self.assertRaises(ConfigError):
            build_config(self.document(), {'BOTS_PROVIDER': 'otro'})

    def test_conversation_cooldown_from_the_environment(self):
        config = build_config(config_document_world(6112), {'BOTS_CONVERSATION_COOLDOWN': '300'})
        self.assertEqual(config.dialogue.conversation_cooldown, 300.0)


if __name__ == '__main__':
    unittest.main()
