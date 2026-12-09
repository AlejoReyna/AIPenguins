"""Bridge Ruffle WebSockets to the two allowed game endpoints only."""
import asyncio
import logging
import os
from collections import Counter
from urllib.parse import urlparse

import websockets

log = logging.getLogger('socket_proxy')

TARGETS = {'/socket/login': ('login', 6112), '/socket/world': ('glaciar', 9876)}
# Defaults for production; a lab can extend them with ALLOWED_ORIGINS (comma-separated),
# e.g. to test from a phone on the LAN without touching this file.
_extra = {o.strip() for o in os.environ.get('ALLOWED_ORIGINS', '').split(',') if o.strip()}
ALLOWED_ORIGINS = {'192.168.0.10', '127.0.0.1', 'localhost', 'club.example.com'} | _extra

MAX_CONNECTIONS = max(1, int(os.environ.get('SOCKET_PROXY_MAX_CONNECTIONS', '120')))
MAX_PER_IP = max(1, int(os.environ.get('SOCKET_PROXY_MAX_PER_IP', '8')))
IDLE_TIMEOUT = max(30.0, float(os.environ.get('SOCKET_PROXY_IDLE_TIMEOUT', '1800')))

_active_total = 0
_active_by_ip: Counter = Counter()


def _peer(websocket):
    peer = websocket.remote_address
    return f'{peer[0]}:{peer[1]}' if peer else 'unknown'


def _client_ip(websocket, headers):
    forwarded = (headers.get('X-Lab-Client-IP') or '').strip()
    if forwarded:
        return forwarded
    peer = websocket.remote_address
    return peer[0] if peer else 'unknown'


async def handle(websocket, path):
    global _active_total
    headers = websocket.request_headers
    origin_raw = headers.get('Origin', '')
    host_raw = headers.get('Host', '')
    origin = urlparse(origin_raw).hostname
    host = urlparse('//' + host_raw).hostname if host_raw else None
    ua = (headers.get('User-Agent') or '')[:160]
    client_ip = _client_ip(websocket, headers)
    if path not in TARGETS:
        log.warning(
            'ws_reject peer=%s client=%s path=%r unknown_path origin_raw=%r origin_host=%r host=%r ua=%r',
            _peer(websocket), client_ip, path, origin_raw, origin, host, ua)
        await websocket.close(code=1008, reason='Unsupported endpoint or origin')
        return
    if origin not in ALLOWED_ORIGINS:
        log.warning(
            'ws_reject peer=%s client=%s path=%s origin_raw=%r origin_host=%r host=%r '
            'allowed_hosts=%s ua=%r',
            _peer(websocket), client_ip, path, origin_raw, origin, host,
            ','.join(sorted(ALLOWED_ORIGINS)), ua)
        await websocket.close(code=1008, reason='Unsupported endpoint or origin')
        return
    if _active_total >= MAX_CONNECTIONS:
        log.warning(
            'ws_reject peer=%s client=%s path=%s reason=capacity active=%d max=%d',
            _peer(websocket), client_ip, path, _active_total, MAX_CONNECTIONS)
        await websocket.close(code=1013, reason='Server busy')
        return
    if _active_by_ip[client_ip] >= MAX_PER_IP:
        log.warning(
            'ws_reject peer=%s client=%s path=%s reason=ip_limit ip_active=%d max_per_ip=%d',
            _peer(websocket), client_ip, path, _active_by_ip[client_ip], MAX_PER_IP)
        await websocket.close(code=1013, reason='Too many connections')
        return

    _active_total += 1
    _active_by_ip[client_ip] += 1
    writer = None
    try:
        log.info('ws_accept peer=%s client=%s path=%s origin_host=%r host=%r active=%d ua=%r',
                 _peer(websocket), client_ip, path, origin, host, _active_total, ua)
        try:
            reader, writer = await asyncio.open_connection(*TARGETS[path])
        except OSError as exc:
            log.error('ws_backend_fail peer=%s client=%s path=%s target=%s:%s err=%s',
                      _peer(websocket), client_ip, path, TARGETS[path][0], TARGETS[path][1], exc)
            await websocket.close(code=1011, reason='Upstream unavailable')
            return

        async def browser_to_server():
            ws_iter = websocket.__aiter__()
            while True:
                try:
                    message = await asyncio.wait_for(ws_iter.__anext__(), timeout=IDLE_TIMEOUT)
                except (StopAsyncIteration, asyncio.TimeoutError):
                    break
                writer.write(message.encode() if isinstance(message, str) else message)
                await writer.drain()

        async def server_to_browser():
            while True:
                try:
                    data = await asyncio.wait_for(reader.read(65536), timeout=IDLE_TIMEOUT)
                except asyncio.TimeoutError:
                    break
                if not data:
                    break
                await websocket.send(data)

        tasks = [asyncio.create_task(browser_to_server()), asyncio.create_task(server_to_browser())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        _active_total = max(0, _active_total - 1)
        if _active_by_ip[client_ip] <= 1:
            _active_by_ip.pop(client_ip, None)
        else:
            _active_by_ip[client_ip] -= 1
        if writer is not None:
            writer.close()
            await writer.wait_closed()
            await websocket.close()
            log.info('ws_close peer=%s client=%s path=%s active=%d',
                     _peer(websocket), client_ip, path, _active_total)


async def main():
    level = getattr(logging, os.environ.get('SOCKET_PROXY_LOG', 'INFO').upper(), logging.INFO)
    logging.basicConfig(level=level, format='socket_proxy %(levelname)s %(message)s')
    log.info('listening allowed_origins=%s targets=%s max_conn=%d max_per_ip=%d',
             ','.join(sorted(ALLOWED_ORIGINS)), list(TARGETS), MAX_CONNECTIONS, MAX_PER_IP)
    async with websockets.serve(handle, '0.0.0.0', 8765, max_size=65536):
        await asyncio.Future()


if __name__ == '__main__':
    asyncio.run(main())
