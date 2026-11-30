"""Loopback-only in-memory DAV fixture for republishing projection tests."""
from __future__ import annotations

import base64
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from typing import Callable
from urllib.parse import urlsplit


class SyntheticPublicationDAV:
    """A deterministic, memory-backed subset of WebDAV for tests."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._files: dict[str, bytes] = {}
        self._collections: set[str] = {""}
        self.calls: list[tuple[str, str, str | None, int]] = []
        self.after_put: Callable[[str], None] | None = None
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def _path(self) -> str:
                path = urlsplit(self.path).path
                if path == "/dav" or path == "/dav/":
                    return ""
                if path.startswith("/dav/"):
                    return path[len("/dav/"):].rstrip("/")
                return path.lstrip("/").rstrip("/")

            def _reply(self, status: int, body: bytes = b"", *, etag: str | None = None):
                self.send_response(status)
                if etag is not None:
                    self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _record(self, path: str, condition: str | None, status: int) -> None:
                with fixture._lock:
                    fixture.calls.append((self.command, path, condition, status))

            def _authorize(self):
                expected = "Basic " + base64.b64encode(b"fixture:unused").decode("ascii")
                if self.path.startswith("/dav/") and self.headers.get("Authorization") == expected:
                    return True
                self._record(self._path(), None, 403)
                self.close_connection = True
                self._reply(403)
                return False

            def do_MKCOL(self):
                if not self._authorize():
                    return
                path = self._path()
                with fixture._lock:
                    exists = path in fixture._collections or path in fixture._files
                    if not exists:
                        fixture._collections.add(path)
                    status = 405 if exists else 201
                    self._record(path, None, status)
                self._reply(status)

            def do_PROPFIND(self):
                if not self._authorize():
                    return
                path = self._path()
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                with fixture._lock:
                    exists = path in fixture._collections
                    status = 207 if exists else 404
                    self._record(path, None, status)
                if exists:
                    body = (b'<?xml version="1.0" encoding="utf-8"?>'
                            b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>/dav/'
                            + path.encode("utf-8") + b'/</d:href><d:propstat><d:prop>'
                            b'<d:resourcetype><d:collection/></d:resourcetype>'
                            b'</d:prop><d:status>HTTP/1.1 200 OK</d:status>'
                            b'</d:propstat></d:response></d:multistatus>')
                    self._reply(status, body)
                else:
                    self._reply(status)

            def do_PUT(self):
                if not self._authorize():
                    return
                path = self._path()
                condition = self.headers.get("If-None-Match")
                raw_length = self.headers.get("Content-Length")
                try:
                    length = int(raw_length) if raw_length is not None else -1
                except ValueError:
                    length = -1
                if condition != "*" or not 0 < length <= 512 * 1024:
                    with fixture._lock:
                        self._record(path, condition, 400)
                    self._reply(400)
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    with fixture._lock:
                        self._record(path, condition, 400)
                    self._reply(400)
                    return
                with fixture._lock:
                    exists = path in fixture._files
                    if not exists:
                        fixture._files[path] = body
                    status = 412 if exists else 201
                    callback = fixture.after_put if status == 201 else None
                    self._record(path, condition, status)
                if callback is not None:
                    callback(path)
                self._reply(status)

            def do_GET(self):
                if not self._authorize():
                    return
                path = self._path()
                with fixture._lock:
                    body = fixture._files.get(path)
                    status = 200 if body is not None else 404
                    self._record(path, None, status)
                self._reply(status, body or b"", etag=f'"{sha256(body).hexdigest()}"' if body is not None else None)

            def _refuse(self):
                path = self._path()
                with fixture._lock:
                    self._record(path, self.headers.get("If-None-Match"), 405)
                self._reply(405)

            do_DELETE = _refuse
            do_POST = _refuse
            do_PATCH = _refuse
            do_OPTIONS = _refuse
            do_HEAD = _refuse
            do_COPY = _refuse
            do_MOVE = _refuse
            do_PROPPATCH = _refuse

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/dav"
        self.username = "fixture"
        self.password = "unused"
        self._thread: threading.Thread | None = None

    @property
    def files(self) -> dict[str, bytes]:
        with self._lock:
            return self._files.copy()

    def __enter__(self) -> SyntheticPublicationDAV:
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join()
