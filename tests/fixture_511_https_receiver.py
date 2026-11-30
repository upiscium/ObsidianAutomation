"""Sealed-loopback HTTPS receiver for the #511 send tests.

This fixture deliberately refuses to start unless the caller has provisioned
the isolated lab described by the #511 test plan.
"""
from __future__ import annotations

import base64
import contextlib
import http.server
import os
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

_REPO_PATH = "/upiscium/ObsidianCore.git"
_MAX_BODY = 8 * 1024 * 1024
_MAX_OUTPUT = 16 * 1024 * 1024
_TIMEOUT = 10


@dataclass(repr=False)
class HttpsReceiver:
    url: str
    ca_file: Path
    username: str
    token: str = field(repr=False)
    events: list[dict[str, str]] = field(default_factory=list)
    updates: list[tuple[str, str, str]] = field(default_factory=list)
    reject_writes: bool = False
    lose_ack: bool = False
    fail_reads_after_receive: bool = False
    _received: bool = field(default=False, repr=False)
    _updates_file: Path = field(default=Path(), repr=False)


def _check_lab() -> None:
    if os.environ.get("OA511_SEND_LAB") != "1":
        raise RuntimeError("OA511_SEND_LAB=1 is required")
    if socket.if_nameindex() != [(1, "lo")]:
        raise RuntimeError("fixture requires an isolated loopback-only network namespace")
    if socket.gethostname() != "oa511-send-qa":
        raise RuntimeError("fixture requires the oa511-send-qa network namespace")
    answers = {item[4][0] for item in socket.getaddrinfo("github.com", 443, type=socket.SOCK_STREAM)}
    if not answers or answers != {"127.0.0.1"}:
        raise RuntimeError("github.com must resolve exclusively to 127.0.0.1 in the sealed lab")


@contextlib.contextmanager
def smart_core(tmp_path: Path, bare: Path):
    """Serve the disposable public Core repository over TLS at 127.0.0.1:443."""
    _check_lab()
    root = Path(tempfile.mkdtemp(prefix="fixture-511-receiver-", dir=Path(tmp_path)))
    key, cert, ca = root / "server.key", root / "server.crt", root / "ca.crt"
    try:
        # CA and leaf are generated per fixture; the endpoint identity is
        # github.com, while binding remains strictly to loopback port 443.
        cakey, cacert = root / "ca.key", root / "ca.crt"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(cakey), "-out", str(cacert), "-days", "1",
                        "-subj", "/CN=OA511 fixture CA",
                        "-addext", "basicConstraints=critical,CA:TRUE"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_TIMEOUT)
        csr = root / "server.csr"
        subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(key), "-out", str(csr), "-subj", "/CN=github.com"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_TIMEOUT)
        ext = root / "server.ext"
        ext.write_text("subjectAltName=DNS:github.com\nbasicConstraints=CA:FALSE\n"
                       "keyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
        subprocess.run(["openssl", "x509", "-req", "-in", str(csr), "-CA", str(cacert),
                        "-CAkey", str(cakey), "-CAcreateserial", "-out", str(cert),
                        "-days", "1", "-extfile", str(ext)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_TIMEOUT)

        repo = Path(bare).resolve(strict=True)
        if not (repo / "HEAD").is_file() or not (repo / "objects").is_dir():
            raise ValueError("bare must be an existing Git repository")
        username, token = "oa511-writer", secrets.token_urlsafe(32)
        updates_file = root / "updates"
        hook = repo / "hooks" / "post-receive"
        if hook.exists():
            raise RuntimeError("refusing to overwrite existing bare-repository hook")
        hook.write_text("#!/bin/sh\nwhile read old new ref; do "
                        "printf '%s %s %s\\n' \"$old\" \"$new\" \"$ref\" >> "
                        + shlex.quote(str(updates_file)) + "; done\n")
        hook.chmod(0o700)

        receiver = HttpsReceiver("https://github.com" + _REPO_PATH, ca, username, token,
                                 _updates_file=updates_file)
        capture_lock = threading.Lock()
        project_root = root / "projects"
        project_root.mkdir()
        (project_root / "upiscium").mkdir()
        (project_root / "upiscium" / "ObsidianCore.git").symlink_to(repo, target_is_directory=True)

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def reply(self, status, body=b"", content_type="application/octet-stream", challenge=False):
                self.send_response(status)
                if challenge:
                    self.send_header("WWW-Authenticate", 'Basic realm="OA511 Core receiver"')
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def dispatch(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                auth = self.headers.get("Authorization")
                try:
                    valid = (auth is not None and auth.startswith("Basic ") and
                             base64.b64decode(auth[6:], validate=True).decode("utf-8") ==
                             username + ":" + token)
                except (ValueError, UnicodeError):
                    valid = False
                if path == _REPO_PATH + "/info/refs" and self.command == "GET" and parsed.query in (
                        "service=git-upload-pack", "service=git-receive-pack"):
                    receiving = parsed.query == "service=git-receive-pack"
                    kind = "receive-discovery" if receiving else "discovery"
                    label = "writer" if receiving and valid else (
                        "none" if auth is None else "unexpected")
                    receiver.events.append({"kind": kind, "method": self.command, "auth": label})
                    if receiving and not valid:
                        self.reply(401, challenge=True)
                    elif not receiving and auth is not None:
                        self.reply(403)
                    elif receiving:
                        self.cgi("GET", b"", parsed.query)
                    elif receiver.fail_reads_after_receive and receiver._received:
                        self.reply(503)
                    else:
                        self.cgi("GET", b"", parsed.query)
                    return
                upload = path == _REPO_PATH + "/git-upload-pack" and self.command == "POST"
                receive = path == _REPO_PATH + "/git-receive-pack" and self.command == "POST"
                if upload:
                    kind = "fetch"
                    label = "none" if auth is None else "unexpected"
                    receiver.events.append({"kind": kind, "method": self.command, "auth": label})
                    if auth is not None:
                        self.reply(403)
                    elif receiver.fail_reads_after_receive and receiver._received:
                        self.reply(503)
                    else:
                        self.cgi("POST", self.body(), "")
                    return
                if receive:
                    label = "writer" if valid else ("none" if auth is None else "unexpected")
                    receiver.events.append({"kind": "receive", "method": self.command, "auth": label})
                    if not valid:
                        self.reply(401, challenge=True)
                        return
                    if receiver.reject_writes:
                        self.reply(403)
                        return
                    with capture_lock:
                        receiver._updates_file.touch(exist_ok=True)
                        offset = receiver._updates_file.stat().st_size
                        output = self.cgi("POST", self.body(), "", respond=False)
                        if output is None:
                            return
                        receiver._received = True
                        with receiver._updates_file.open("rb") as evidence:
                            evidence.seek(offset)
                            for line in evidence.read().decode("ascii", errors="ignore").splitlines():
                                fields = line.split(" ", 2)
                                if len(fields) == 3:
                                    receiver.updates.append(tuple(fields))
                    if receiver.lose_ack:
                        self.reply(502)
                    else:
                        self.cgi_response(output)
                    return
                self.reply(404)

            def body(self):
                if self.headers.get("Transfer-Encoding") is not None:
                    return None
                try:
                    length = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    return None
                if not 0 <= length <= _MAX_BODY:
                    return None
                return self.rfile.read(length)

            def cgi(self, method, body, query, respond=True):
                if body is None:
                    self.reply(413)
                    return None
                path = urllib.parse.urlsplit(self.path).path
                env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": "/dev/null",
                       "GIT_CONFIG_NOSYSTEM": "1", "GIT_PROJECT_ROOT": str(project_root),
                       "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path,
                       "REQUEST_METHOD": method, "QUERY_STRING": query,
                       "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                       "CONTENT_LENGTH": str(len(body)), "REMOTE_USER": username,
                       "GIT_PROTOCOL": self.headers.get("Git-Protocol", "")}
                try:
                    p = subprocess.run(["git", "http-backend"], input=body, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, env=env, timeout=_TIMEOUT, check=False)
                    if p.returncode or len(p.stdout) > _MAX_OUTPUT:
                        self.reply(502)
                        return None
                    headers, sep, content = p.stdout.partition(b"\r\n\r\n")
                    if not sep:
                        headers, sep, content = p.stdout.partition(b"\n\n")
                    status, ctype = 200, "application/octet-stream"
                    for line in headers.decode("latin1").splitlines():
                        if line.lower().startswith("status:"):
                            status = int(line.split(":", 1)[1].strip().split()[0])
                        elif line.lower().startswith("content-type:"):
                            ctype = line.split(":", 1)[1].strip()
                    result = (status, content, ctype)
                    if respond:
                        self.reply(*result)
                    return result
                except subprocess.TimeoutExpired:
                    self.reply(504)
                    return None

            def cgi_response(self, result):
                if isinstance(result, tuple):
                    self.reply(*result)
                else:
                    self.reply(502)

            do_GET = dispatch
            do_POST = dispatch

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 443), Handler)
        server.daemon_threads = True
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield receiver
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=_TIMEOUT)
            hook.unlink(missing_ok=True)
    finally:
        shutil.rmtree(root, ignore_errors=True)
