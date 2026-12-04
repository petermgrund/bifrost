import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from bifrost.core import ids


@pytest.fixture
def script_ids(monkeypatch):
    """Make generate_gramps_id propose the given candidates first, in order"""
    def script(*candidates):
        queue = list("".join(candidates))
        monkeypatch.setattr(ids, "secrets", SimpleNamespace(
            choice=lambda seq: queue.pop(0) if queue else secrets.choice(seq)))
    return script


@pytest.fixture
def web():
    pages, hits = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, text = pages.get(self.path, (404, "not found"))
            body = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_address[1]}", pages=pages, hits=hits)
    server.shutdown()
    server.server_close()


@pytest.fixture
def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
