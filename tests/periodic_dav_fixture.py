"""Disposable HTTP DAV server over a private Unix socket or TCP loopback."""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import MutableMapping
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import http.client
from pathlib import Path
import re
import socket
from socketserver import UnixStreamServer
from tempfile import TemporaryDirectory
import threading
from urllib.parse import quote, unquote

from test_303_v1b2_dav_verifier import FakeNextcloud, ORIGIN, PREFIX


class _UnixHttpConnection(http.client.HTTPConnection):
    def __init__(self, host, address, timeout):
        super().__init__(host, timeout=timeout)
        self._address = address

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._address)


class _IndexedMap(MutableMapping):
    """Fixture registry: even direct test edits, ACL changes and A→B→A advance the epoch."""

    def __init__(self, state, values):
        self._state, self._values = state, values

    def __getitem__(self, key):
        return self._values[key]

    def __setitem__(self, key, value):
        self._values[key] = value
        self._state.epoch += 1

    def __delitem__(self, key):
        del self._values[key]
        self._state.epoch += 1

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


class _ServerState:
    def __init__(self):
        self.nc = FakeNextcloud()
        self.epoch = 0
        for attr in ("nodes", "perms", "owners"):
            setattr(self.nc, attr, _IndexedMap(self, getattr(self.nc, attr)))
        self.contents = _IndexedMap(self, {path: b"" for path, (_, is_dir, _) in self.nc.nodes.items() if not is_dir})
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.on_put = None
        self.on_get = None
        self.get_media = "application/octet-stream"
        self.truncate_section_get = False
        self.before_create = None
        self.before_update = None
        self.on_update = None
        self.listing_response = None
        self._next_id = max(node[0] for node in self.nc.nodes.values()) + 1
        self.nc.row_hook = lambda path, xml: re.sub(
            r"<d:getetag>[^<]*</d:getetag>", f"<d:getetag>{self.etag(path)}</d:getetag>", xml, count=1)

    def etag(self, path: str) -> str:
        # Model the *qualified* provider contract, not ordinary WebDAV: the
        # same leaf ID under a different ancestry cannot satisfy the old tag.
        parts = path.split("/") if path else []
        ids = tuple(self.nc.nodes["/".join(parts[:n])][0] for n in range(len(parts) + 1))
        payload = self.contents.get(path, b"") if path else str(self.epoch).encode()
        if self.nc.nodes[path][1] and (
                re.search(r"/02-Task(?:/[0-9]{4}(?:/[0-9]{2})?)?$", path)
                or re.search(r"/01-MonthlyNote/[0-9]{4}$", path)):
            # Qualified parent tags bind ancestry and the indexed epoch.
            payload = str(self.epoch).encode()
        digest = sha256(repr(ids).encode("ascii") + b"\0" + payload)
        return f'"{digest.hexdigest()}"'

    def file(self, path: str, content: bytes = b"") -> None:
        if path not in self.nc.nodes:
            self.nc.nodes[path] = (self._allocate_id(), False, "")
        elif self.nc.nodes[path][1]:
            raise ValueError("path_is_directory")
        self.contents[path] = bytes(content)

    def folder(self, path: str) -> None:
        if path in self.nc.nodes:
            if not self.nc.nodes[path][1]:
                raise ValueError("path_is_file")
            return
        self.nc.nodes[path] = (self._allocate_id(), True, "")

    def _allocate_id(self) -> int:
        value = self._next_id
        self._next_id += 1
        return value

    def _connect(self, host, port, *, timeout=None, context=None):
        if host != ORIGIN.split("://", 1)[1] or port != 443:
            raise OSError("unexpected origin")
        if isinstance(self._address, tuple):
            return http.client.HTTPConnection(*self._address, timeout=timeout)
        return _UnixHttpConnection(host, self._address, timeout)

    def factory(self, saved, target, folders):
        from obsidian_automation.periodic_note_dav import PeriodicDavTransport
        return PeriodicDavTransport(saved, target, folders, connection_factory=self._connect)

    def inventory_factory(self, saved, system_folder):
        from obsidian_automation.recurring_inventory_dav import RecurringReadTransport
        return RecurringReadTransport(saved, system_folder, connection_factory=self._connect)

    def recurring_factory(self, saved, target):
        from obsidian_automation.recurring_create_dav import RecurringCreateTransport
        return RecurringCreateTransport(saved, target, connection_factory=self._connect)

    def subscription_read_factory(self, saved, target):
        from obsidian_automation.subscription_dav import SubscriptionReadTransport
        return SubscriptionReadTransport(saved, target, connection_factory=self._connect)

    def subscription_write_factory(self, saved, target):
        from obsidian_automation.subscription_dav import SubscriptionWriteTransport
        return SubscriptionWriteTransport(saved, target, connection_factory=self._connect)

    def section_request(self, *, method, target_url, username, password,
                        headers, body, timeout, response_limit):
        """HTTP transport callback for the daily section writer."""
        from obsidian_automation.core_promotion_transport import HTTPResponse
        from test_303_v1d_vault_root_activation import NC

        prefix = f"{ORIGIN}{PREFIX}"
        if not target_url.startswith(prefix):
            raise AssertionError(f"unexpected DAV URL: {target_url}")
        path = unquote(target_url[len(prefix):])
        if username != NC["nextcloud_user"] or password != NC["nextcloud_password"]:
            raise AssertionError("unexpected DAV credentials")
        if timeout <= 0 or response_limit <= 0:
            raise AssertionError("invalid transport limits")
        connection = (_UnixHttpConnection("localhost", self._address, timeout)
                      if not isinstance(self._address, tuple)
                      else http.client.HTTPConnection(*self._address, timeout=timeout))
        try:
            connection.request(method, PREFIX + quote(path, safe="/"),
                               body=body, headers=headers)
            response = connection.getresponse()
            payload = response.read(response_limit + 1)
            if len(payload) > response_limit:
                raise AssertionError("DAV response exceeded requested limit")
            return HTTPResponse(status=response.status, body=payload,
                                etag=response.getheader("ETag"))
        finally:
            connection.close()


@contextmanager
def periodic_server(*, tcp=False):
    state = _ServerState()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def _path(self):
            raw = self.path.split("?", 1)[0]
            if not raw.startswith(PREFIX):
                return None
            return unquote(raw[len(PREFIX):].rstrip("/"))

        def _send(self, status, body=b"", headers=None):
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _record(self, path):
            state.calls.append((self.command, path, dict(self.headers.items())))

        def _parent_condition(self, path):
            parent = path.rpartition("/")[0]
            if parent not in state.nc.nodes:
                return 409
            tag = state.etag(parent)
            expected = f"<{ORIGIN}{PREFIX}{quote(parent, safe='/')}/> ([{tag}])"
            if self.headers.get("If") != expected:
                return 412
            return None

        def _precondition(self, path):
            if state.before_create:
                state.before_create(state, self.command, path)
            if (refused := self._parent_condition(path)) is not None:
                return refused
            if self.headers.get("If-None-Match") != "*":
                return 428
            return None

        def do_PROPFIND(self):
            path = self._path()
            self._record(path if path is not None else "")
            request = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if path is None or path not in state.nc.nodes:
                return self._send(404)
            if not state.nc.nodes[path][1]:
                return self._send(405)
            paths = [path]
            if self.headers.get("Depth") == "1":
                paths.extend(state.nc.children(path))
            rows = [state.nc.row(p) for p in paths]
            if b"contained-file-count" in request:
                members = state.nc.children(path)
                folders = sum(state.nc.nodes[p][1] for p in members)
                counts = (f"<nc:contained-file-count>{len(members)-folders}</nc:contained-file-count>"
                          f"<nc:contained-folder-count>{folders}</nc:contained-folder-count>")
                rows[0] = rows[0].replace("</d:prop>", counts + "</d:prop>", 1)
            xml = ('<?xml version="1.0" encoding="utf-8"?><d:multistatus xmlns:d="DAV:" '
                    'xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns">'
                   + "".join(rows) + "</d:multistatus>")
            status, headers = 207, {"Content-Type": "application/xml; charset=utf-8"}
            if state.listing_response:
                status, xml, extra = state.listing_response(path, self.headers["Depth"], xml)
                headers.update(extra)
            self._send(status, xml.encode(), headers)

        def do_PUT(self):
            path = self._path()
            self._record(path if path is not None else "")
            if path is None:
                return self._send(404)
            content = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if "If-Match" in self.headers:
                if state.before_update:
                    state.before_update(state, path)
                if (refused := self._parent_condition(path)) is not None:
                    return self._send(refused)
                if (path not in state.nc.nodes or state.nc.nodes[path][1]
                        or self.headers.get("If-Match") != state.etag(path)):
                    return self._send(412, headers={"ETag": state.etag(path)
                                                    if path in state.nc.nodes else ""})
                hook_result = state.on_update(state, path, content) if state.on_update else None
                if hook_result == "drop":
                    self.close_connection = True
                    return
                if isinstance(hook_result, int):
                    return self._send(hook_result)
                state.file(path, content)
                return self._send(204, headers={"ETag": state.etag(path)})
            if (refused := self._precondition(path)) is not None:
                return self._send(refused)
            hook_result = state.on_put(state, path, content) if state.on_put else None
            if hook_result == "drop":
                self.close_connection = True
                return
            if isinstance(hook_result, int):
                return self._send(hook_result)
            if path in state.nc.nodes:
                return self._send(412)
            parent = path.rsplit("/", 1)[0] if "/" in path else ""
            if parent not in state.nc.nodes or not state.nc.nodes[parent][1]:
                return self._send(409)
            state.file(path, content)
            self._send(201)

        def do_GET(self):
            path = self._path()
            self._record(path if path is not None else "")
            if path is None or path not in state.nc.nodes or state.nc.nodes[path][1]:
                return self._send(404)
            hook_result = state.on_get(state, path) if state.on_get else None
            if hook_result == "short_body":
                # The received bytes could even equal the desired note; a
                # body shorter than its framing still proves nothing.
                data = state.contents[path]
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown")
                self.send_header("ETag", state.etag(path))
                self.send_header("Content-Length", str(len(data) + 1))
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True
                return
            if hook_result is not None:
                return self._send(hook_result)
            etag = state.etag(path)
            if self.headers.get("If-Match") not in (None, etag):
                return self._send(412, headers={"ETag": etag})
            if state.truncate_section_get and self.headers.get("Accept") == "text/markdown":
                content = state.contents[path]
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("ETag", etag)
                self.end_headers()
                self.wfile.write(content[:-len(b"important trailing text\n")])
                self.close_connection = True
                return
            content_type = ("text/markdown; charset=utf-8"
                            if self.headers.get("Accept") == "text/markdown"
                            else state.get_media)
            self._send(200, state.contents.get(path, b""), {
                "Content-Type": content_type, "ETag": etag,
            })

        def do_MKCOL(self):
            path = self._path()
            self._record(path if path is not None else "")
            if path is None:
                return self._send(404)
            if (refused := self._precondition(path)) is not None:
                return self._send(refused)
            if path in state.nc.nodes:
                return self._send(405)
            parent = path.rsplit("/", 1)[0] if "/" in path else ""
            if parent not in state.nc.nodes or not state.nc.nodes[parent][1]:
                return self._send(409)
            state.folder(path)
            self._send(201)

    # Each walk opens many one-shot HTTP connections. Exercise the same HTTP
    # framing and disconnects without depending on ephemeral TCP port churn;
    # a separate three-request smoke still covers the TCP boundary.
    with TemporaryDirectory(prefix="oa-dav-") as tmp:
        with (HTTPServer(("127.0.0.1", 0), Handler) if tcp else
              UnixStreamServer(str(Path(tmp) / "dav.sock"), Handler)) as httpd:
            state._address = httpd.server_address
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield state
            finally:
                httpd.shutdown()
                thread.join()
