"""Deterministic loopback-only DAV fixture for selection recheck tests."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from typing import Callable


class SyntheticRecheckDAV:
    """In-memory DAV-like server with strong, revision-sensitive ETags."""

    def __init__(self, originals: dict[str, bytes]):
        self._lock = threading.RLock()
        self._data = dict(originals)
        if any(not path.startswith("04-AI/") or path.startswith("/") for path in self._data):
            raise ValueError("paths must be canonical 04-AI/... paths without /dav/")
        self._revisions = {path: 1 for path in self._data}
        self.calls: list[tuple[str, str, str | None, int]] = []
        self.after_get: Callable[[SyntheticRecheckDAV, int], None] | None = None
        self._request_count = 0
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def _respond(self):
                canonical = self.path.removeprefix("/dav/") if self.path.startswith("/dav/") else self.path
                method = self.command
                condition = self.headers.get("If-Match")
                with fixture._lock:
                    fixture._request_count += 1
                    count = fixture._request_count
                    body = fixture._data.get(canonical)
                    revision = fixture._revisions.get(canonical)
                    tag = f'"r{revision}"' if revision is not None else None
                    if body is None:
                        status = 404
                    elif method not in ("GET", "HEAD"):
                        status = 405
                    elif condition is not None and condition != tag:
                        status = 412
                    else:
                        status = 200
                    fixture.calls.append((method, canonical, condition, status))
                    callback = fixture.after_get if method == "GET" else None

                self.send_response(status)
                if status == 200:
                    self.send_header("ETag", tag)
                    self.send_header("Content-Length", str(len(body) if method == "GET" else 0))
                    if method == "GET":
                        self.end_headers()
                        if callback is not None:
                            callback(fixture, count)
                        self.wfile.write(body)
                        return
                else:
                    self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = _respond
            do_HEAD = _respond
            do_DELETE = _respond
            do_PUT = _respond
            do_POST = _respond
            do_OPTIONS = _respond
            do_PROPFIND = _respond
            do_PATCH = _respond
            do_TRACE = _respond
            do_COPY = _respond
            do_MOVE = _respond
            do_MKCOL = _respond
            do_PROPPATCH = _respond

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread: threading.Thread | None = None

    def __enter__(self):
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join()

    def edit(self, path: str, contents: bytes, *, violate_validator: bool = False) -> None:
        with self._lock:
            if path not in self._data:
                raise KeyError(path)
            self._data[path] = contents
            if not violate_validator:  # explicit broken-provider control only
                self._revisions[path] += 1

    def contents(self, path: str) -> bytes:
        with self._lock:
            return self._data[path]
