import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from helpers import Request, add_fake

from soteria import dockerctl
from soteria.engine import App


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("SOTERIA_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(dockerctl, "SOCKET", str(tmp_path / "no-docker.sock"))


@pytest.fixture
def app(tmp_path):
    app = App(tmp_path / "config")
    app.db.set("min_free_gb", 0)
    yield app
    app.stop()
    app.db.close()


@pytest.fixture
def fake(app):
    return add_fake(app)


@pytest.fixture
def serve():
    """Start a mock server. `handle(request)` returns (status, body) or (status, body, headers)."""
    servers = []

    def start(handle):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self):
                status, body, *headers = handle(Request(self))
                if isinstance(body, dict | list):
                    body = json.dumps(body)
                body = body.encode() if isinstance(body, str) else body
                self.send_response(status)
                for k, v in (headers[0] if headers else {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_DELETE = answer

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()
