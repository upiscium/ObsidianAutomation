"""In-memory, loopback-only DAV fixture for conditional deletion tests."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import secrets
import re
import threading
from typing import Callable
from urllib.parse import urlsplit


_PREFIX = "/__oa309_fixture_v1__/"
_TARGET = re.compile(r"04-AI/(?:00-Input|10-Context|20-Generation|30-Validation)/[0-9a-f]{64}\.md")


class SyntheticDeleteDAV:
    def __init__(self, originals: dict[str, bytes]):
        self._lock = threading.RLock()
        self._data = dict(originals)
        self._enrolled = frozenset(originals)
        if any(not isinstance(p, str) or p.startswith("/") or ".." in p.split("/") for p in self._data):
            raise ValueError("paths must be canonical relative paths")
        self._revisions = {p: 1 for p in self._data}
        self._next_revision = 2
        self.calls: list[tuple[str, str, str | None, int | str]] = []
        self.instance = secrets.token_hex(32)
        self._faults: dict[tuple[str, str], int | str] = {}
        self.close_on_get = False
        self.on_get: Callable[[SyntheticDeleteDAV, str], None] | None = None
        self.before_delete: Callable[[SyntheticDeleteDAV, str], None] | None = None
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def path_for(self) -> str | None:
                path = urlsplit(self.path).path
                prefix = f"{_PREFIX}{fixture.instance}/dav/"
                return path[len(prefix):] if path.startswith(prefix) else None

            def reply(self, status: int, body: bytes = b"", *, etag: str | None = None, scoped=True):
                self.send_response(status)
                if scoped:
                    self.send_header("X-OA309-Fixture", fixture.instance)
                if etag is not None:
                    self.send_header("ETag", etag)
                if status != 204:
                    self.send_header("Content-Length", str(len(body)))
                if self.command == "GET" and fixture.close_on_get:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def handle_request(self):
                path = self.path_for()
                canonical = path or urlsplit(self.path).path
                condition = self.headers.get("If-Match")
                method = self.command
                if path is None or self.headers.get_all("X-OA309-Fixture") != [fixture.instance]:
                    with fixture._lock:
                        fixture.calls.append((method, canonical, condition, 404))
                    self.reply(404, scoped=False)
                    return

                with fixture._lock:
                    fault = fixture._faults.pop((method, path), None)
                if fault == "lost_before":
                    with fixture._lock:
                        fixture.calls.append((method, path, condition, "lost_before"))
                    self.close_connection = True
                    return
                if isinstance(fault, int):
                    with fixture._lock:
                        fixture.calls.append((method, path, condition, fault))
                    self.reply(fault)
                    return

                if method == "GET":
                    with fixture._lock:
                        body = fixture._data.get(path)
                        status = 200 if body is not None else 404
                        tag = f'"r{fixture._revisions[path]}"' if body is not None else None
                    with fixture._lock:
                        fixture.calls.append((method, path, condition, status))
                    callback = fixture.on_get
                    if callback:
                        callback(fixture, path)
                    self.reply(status, body or b"", etag=tag)
                    return

                if method == "DELETE":
                    callback = fixture.before_delete
                    if callback:
                        callback(fixture, path)
                    allowed = path in fixture._enrolled and _TARGET.fullmatch(path) is not None
                    with fixture._lock:
                        present = path in fixture._data
                        tag = f'"r{fixture._revisions[path]}"' if present else None
                        valid = allowed and present and self.headers.get_all("If-Match") == [tag]
                        if valid and fault != "ack_without_effect":
                            del fixture._data[path]
                        status = 204 if valid else (412 if present else 404)
                        log_status = "lost_after" if valid and fault == "lost_after" else status
                        fixture.calls.append((method, path, condition, log_status))
                    if log_status == "lost_after":
                        self.close_connection = True
                        return
                    self.reply(status)
                    return

                with fixture._lock:
                    fixture.calls.append((method, path, condition, 405))
                self.reply(405)

            do_GET = handle_request
            do_DELETE = handle_request

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread: threading.Thread | None = None

    @property
    def files(self) -> dict[str, bytes]:
        with self._lock:
            return self._data.copy()

    def edit(self, path: str, body: bytes, *, same_tag: bool = False) -> None:
        with self._lock:
            self._data[path] = body
            if not same_tag or path not in self._revisions:
                self._revisions[path] = self._next_revision
                self._next_revision += 1

    def fault_next(self, method: str, path: str, action: int | str) -> None:
        if action not in (500, 409, 202, 404, "lost_before", "lost_after", "ack_without_effect"):
            raise ValueError("unsupported fault action")
        with self._lock:
            self._faults[(method.upper(), path)] = action

    def __enter__(self) -> SyntheticDeleteDAV:
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread:
            self._thread.join()
