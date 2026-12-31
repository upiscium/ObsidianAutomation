"""What request_json puts on the wire, against a loopback server."""
import json
import re
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from obsidian_automation.openai_compatible import (
    CLIENT_NAME, OpenAICompatibleProviderError, request_json,
)

PAYLOAD = {"model": "m", "messages": [{"role": "user", "content": "こんにちは"}], "stream": False}


@contextmanager
def server(status=200, answer=b'{"ok": true}'):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers, body))
            self.send_response(status)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/v1", seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def post(base_url, **more):
    return request_json(base_url, method="POST", path="/chat/completions",
                        payload=PAYLOAD, timeout=5, **more)


def test_the_client_name_goes_in_one_header_and_nowhere_else():
    # TSUMGI's rule for a name; it silently records a name that breaks it, or comes twice, as none.
    assert re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", CLIENT_NAME)
    with server() as (base_url, seen):
        assert post(base_url, api_key="synthetic-key") == {"ok": True}
    [(path, headers, body)] = seen
    assert path == "/v1/chat/completions"
    assert headers.get_all("X-TSUMGI-Client") == ["obsidian-automation"]
    assert headers["Authorization"] == "Bearer synthetic-key"
    assert headers["Content-Type"] == headers["Accept"] == "application/json"
    assert json.loads(body) == PAYLOAD
    assert CLIENT_NAME.encode() not in body


def test_a_refusal_is_reported_by_status_only():
    with server(status=400, answer=b'{"error": "private detail"}') as (base_url, seen):
        with pytest.raises(OpenAICompatibleProviderError) as caught:
            post(base_url)
    assert str(caught.value) == "OpenAI-compatible HTTP request failed with status 400"
    assert len(seen) == 1
