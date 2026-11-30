"""Private, in-process TLS DAV fixture for promotion transport tests."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ssl
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

from fixture_317_roles import LAB, guard_namespace

_TARGET = "/dav/Vault/98-System/task.js"
_MAX_BODY = 4 * 1024 * 1024


@dataclass(repr=False)
class _Fixture:
    base_url: str
    ca_file: Path
    body: bytes
    events: list[tuple[str, int, str | None, str | None]] = field(default_factory=list)
    edit_on_put: bytes | None = None

    def __repr__(self) -> str:
        return f"<promotion_dav fixture at {self.base_url!r}>"


@contextmanager
def promotion_dav(
    directory: Path, *, initial: bytes, principal: str, token: str
) -> Iterator[_Fixture]:
    """Serve the single synthetic DAV member over loopback TLS."""
    guard_namespace()
    if directory != LAB / "tls" or not 0 < len(initial) <= _MAX_BODY:
        raise ValueError("invalid isolated DAV fixture")
    directory.mkdir(mode=0o755, exist_ok=False)
    config = directory / "openssl.cnf"
    key = directory / "server.key"
    cert = directory / "server.crt"
    config.write_text(
        "[req]\n"
        "prompt = no\n"
        "distinguished_name = dn\n"
        "x509_extensions = extensions\n"
        "[dn]\n"
        "CN = 127.0.0.1\n"
        "[extensions]\n"
        "subjectAltName = IP:127.0.0.1\n"
        "basicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,digitalSignature,keyCertSign\n",
        encoding="ascii",
    )
    subprocess.run(
        ["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-days", "1", "-keyout", str(key), "-out", str(cert), "-config", str(config)],
        check=True, timeout=15, umask=0o077, capture_output=True,
    )
    cert.chmod(0o444)  # public CA for the per-test TLS listener, NOT the private key or a system trust store
    assert key.stat().st_mode & 0o077 == 0

    expected = base64.b64encode(f"{principal}:{token}".encode("utf-8"))
    state = _Fixture("", cert, bytes(initial))
    state_lock = threading.Lock()
    revision = 1

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = False

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _format: str, *args: object) -> None:
            return

        def _read_body(self):
            lengths = self.headers.get_all("Content-Length", [])
            if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
                    or len(lengths[0]) > 7 or int(lengths[0]) > _MAX_BODY or "Transfer-Encoding" in self.headers):
                return None
            size = int(lengths[0])
            raw = self.rfile.read(size)
            return raw if len(raw) == size else None

        def _respond(
            self, status: int, *, data: bytes = b"", etag: str | None = None
        ) -> None:
            self.send_response(status)
            if etag is not None:
                self.send_header("ETag", etag)
            if status != 204:
                self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection","close")
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _handle(self, method: str) -> None:
            nonlocal revision
            self.close_connection = True
            payload = self._read_body() if method == "PUT" else None
            auth = self.headers.get("Authorization", "")
            valid_auth = hmac.compare_digest(
                auth.encode("utf-8"), b"Basic " + expected
            )
            guards = self.headers.get_all("If-Match", [])
            tag = guards[0] if len(guards) == 1 else None
            with state_lock:
                reply, returned_tag = b"", None
                if not valid_auth:
                    status = 401
                elif self.path != _TARGET:
                    status = 404
                elif method == "GET":
                    status = 200
                    payload = reply = state.body
                    returned_tag = f'"r{revision}"'
                elif method != "PUT":
                    status = 405
                elif payload is None:
                    status = 400
                else:
                    if state.edit_on_put is not None:
                        state.body = bytes(state.edit_on_put)
                        state.edit_on_put = None
                        revision += 1
                    if tag is None:
                        status = 428
                    elif tag != f'"r{revision}"':
                        status = 412
                    else:
                        state.body = payload
                        revision += 1
                        status = 204
                state.events.append((method, status, returned_tag or tag,
                                     hashlib.sha256(payload).hexdigest() if payload is not None else None))
                self._respond(status, data=reply, etag=returned_tag)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

        def do_HEAD(self) -> None:
            self._handle("HEAD")

    server = Server(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=cert, keyfile=key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    host, port = server.server_address
    assert host == "127.0.0.1"
    state.base_url = f"https://127.0.0.1:{port}/dav/Vault"
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), name="promotion-dav", daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()
