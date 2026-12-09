"""Origin gate logging for the WebSocket proxy (no live sockets)."""
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.modules.setdefault('websockets', MagicMock())

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('socket_proxy', ROOT / 'containers/runtime/socket_proxy.py')
socket_proxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(socket_proxy)


class SocketProxyLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_reject_unknown_origin_emits_warning(self):
        websocket = MagicMock()
        websocket.request_headers = {'Origin': 'https://evil.test', 'Host': 'club.lab.dev', 'User-Agent': 'Brave'}
        websocket.remote_address = ('198.51.100.2', 4242)
        websocket.close = AsyncMock()

        with self.assertLogs('socket_proxy', level='WARNING') as captured:
            await socket_proxy.handle(websocket, '/socket/login')

        self.assertIn('ws_reject', captured.output[0])
        self.assertIn('evil.test', captured.output[0])
        websocket.close.assert_awaited_once_with(code=1008, reason='Unsupported endpoint or origin')

    async def test_accept_allowed_origin_emits_info(self):
        websocket = MagicMock()
        websocket.request_headers = {'Origin': 'https://127.0.0.1:8080', 'Host': '127.0.0.1:8080'}
        websocket.remote_address = ('127.0.0.1', 5555)
        websocket.close = AsyncMock()
        # Stop before opening the upstream AS2 port.
        websocket.__aiter__ = lambda self: self
        websocket.__anext__ = AsyncMock(side_effect=StopAsyncIteration)

        with unittest.mock.patch.object(socket_proxy.asyncio, 'open_connection',
                                        AsyncMock(side_effect=OSError('refused'))):
            with self.assertLogs('socket_proxy', level='ERROR') as captured:
                await socket_proxy.handle(websocket, '/socket/login')

        self.assertTrue(any('ws_backend_fail' in line for line in captured.output))
        self.assertEqual(socket_proxy._active_total, 0)
        self.assertEqual(len(socket_proxy._active_by_ip), 0)

    async def test_reject_over_global_capacity_before_opening_upstream(self):
        websocket = MagicMock()
        websocket.request_headers = {'Origin': 'https://127.0.0.1:8080', 'Host': '127.0.0.1:8080'}
        websocket.remote_address = ('127.0.0.1', 5556)
        websocket.close = AsyncMock()
        open_mock = AsyncMock()

        with unittest.mock.patch.object(socket_proxy, '_active_total', socket_proxy.MAX_CONNECTIONS), \
                unittest.mock.patch.object(socket_proxy.asyncio, 'open_connection', open_mock):
            with self.assertLogs('socket_proxy', level='WARNING') as captured:
                await socket_proxy.handle(websocket, '/socket/login')

        self.assertTrue(any('reason=capacity' in line for line in captured.output))
        websocket.close.assert_awaited_once_with(code=1013, reason='Server busy')
        open_mock.assert_not_called()

    async def test_reject_over_per_ip_limit_using_forwarded_header(self):
        websocket = MagicMock()
        websocket.request_headers = {
            'Origin': 'https://127.0.0.1:8080',
            'Host': '127.0.0.1:8080',
            'X-Lab-Client-IP': '203.0.113.9',
        }
        websocket.remote_address = ('127.0.0.1', 5557)
        websocket.close = AsyncMock()
        open_mock = AsyncMock()

        with unittest.mock.patch.dict(socket_proxy._active_by_ip, {'203.0.113.9': socket_proxy.MAX_PER_IP}), \
                unittest.mock.patch.object(socket_proxy.asyncio, 'open_connection', open_mock):
            with self.assertLogs('socket_proxy', level='WARNING') as captured:
                await socket_proxy.handle(websocket, '/socket/world')

        self.assertTrue(any('reason=ip_limit' in line and '203.0.113.9' in line for line in captured.output))
        websocket.close.assert_awaited_once_with(code=1013, reason='Too many connections')
        open_mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
