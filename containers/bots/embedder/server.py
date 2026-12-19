"""Embedding sidecar: POST /embed on loopback, nothing else.

Runs next to the bots process in the same pod and listens on 127.0.0.1 only, so no
Service, Ingress or other pod can reach it. Requests are serial (one ONNX thread),
small (a few short texts) and bounded; anything else is a 4xx without detail.
It holds no secrets and makes no outbound connections.
"""
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

from embed_core import Embedder

MAX_BODY = 16 * 1024
MAX_TEXTS = 4
logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s %(message)s')
logger = logging.getLogger('embedder')


class Handler(BaseHTTPRequestHandler):
    embedder = None
    server_version = 'embedder/1'
    sys_version = ''

    def log_message(self, *args):  # request lines would carry nothing useful
        return

    def _send(self, status, document):
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/healthz':
            self._send(200, self.embedder.describe())
        else:
            self._send(404, {'error': 'not_found'})

    def do_POST(self):
        if self.path != '/embed':
            return self._send(404, {'error': 'not_found'})
        try:
            length = int(self.headers.get('Content-Length', '-1'))
        except ValueError:
            length = -1
        if not 0 < length <= MAX_BODY:
            return self._send(413, {'error': 'body_size'})
        try:
            document = json.loads(self.rfile.read(length))
            texts = document['texts']
            if (not isinstance(texts, list) or not 0 < len(texts) <= MAX_TEXTS
                    or not all(isinstance(t, str) and t.strip() for t in texts)):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self._send(400, {'error': 'bad_request'})
        vectors = self.embedder.embed(texts)
        self._send(200, {**self.embedder.describe(), 'vectors': vectors})


def main():
    Handler.embedder = Embedder()
    port = int(os.environ.get('EMBEDDER_PORT', '9104'))
    # Loopback in the pod. EMBEDDER_HOST=0.0.0.0 exists only for a local eval run behind
    # `docker run -p 127.0.0.1:9104:9104`; never set it in the cluster.
    host = os.environ.get('EMBEDDER_HOST', '127.0.0.1')
    server = HTTPServer((host, port), Handler)
    logger.info('embedder ready: %s dim=%d', Handler.embedder.model, Handler.embedder.dim)
    server.serve_forever()


if __name__ == '__main__':
    main()
