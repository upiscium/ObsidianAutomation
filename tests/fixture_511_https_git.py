"""Disposable, authenticated HTTPS Git origin for the #511 integration tests.

``events`` contains only ``{"method": ..., "kind": ..., "authenticated": ...}``
 records; it deliberately excludes URLs, credentials, and request bodies.
"""

from __future__ import annotations

import base64
import contextlib
import http.server
import os
import json
import shutil
import ssl
import subprocess
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path


_REPO_PATH = "/private/upiscium/ObsidianVault.git"
_META = "/private/api/v1/repos/upiscium/ObsidianVault"
_BRANCH = _META + "/branches/main"
_MAX_BODY = 8 * 1024 * 1024
_MAX_OUTPUT = 16 * 1024 * 1024
_TIMEOUT = 10


@dataclass(repr=False)
class HttpsGitSource:
    url: str
    ca_file: str
    username: str
    token: str
    writer_token: str
    events: list[dict] = field(default_factory=list)
    metadata_id: int | None = None
    metadata_sha: str | None = None
    writable: bool = False
    metadata_changes_after_fetch: bool = False
    redirect_git: bool = False


@contextlib.contextmanager
def smart_source(tmp_path, source_bare, *, repository_id=511):
    """Run a loopback TLS smart-HTTP origin around an existing bare repo."""
    root = Path(tmp_path)
    certdir = Path(tempfile.mkdtemp(prefix="fixture-511-", dir=root))
    key, cert, ca = certdir / "server.key", certdir / "server.crt", certdir / "ca.crt"
    try:
        # A self-signed test CA/server cert with the required IP SAN. Client
        # verification remains enabled by supplying this CA to Git.
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
            "-addext", "basicConstraints=critical,CA:TRUE",
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_TIMEOUT)
        shutil.copyfile(cert, ca)
        source = HttpsGitSource("", str(ca), "fixture-user", os.urandom(24).hex(), os.urandom(24).hex())
        project_root = certdir / "projects"
        project_path = project_root / "private/upiscium/ObsidianVault.git"
        project_path.parent.mkdir(parents=True)
        project_path.symlink_to(Path(source_bare).resolve(), target_is_directory=True)

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def respond(self, status, body, content_type="application/json"):
                if len(body) > _MAX_OUTPUT:
                    status, body = 500, b""
                self.send_response(status)
                if status == 401:
                    self.send_header("WWW-Authenticate", 'Basic realm="private-read-fixture"')
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def auth_ok(self):
                value = self.headers.get("Authorization", "")
                try:
                    if value.startswith("Basic "):
                        decoded = base64.b64decode(value[6:], validate=True).decode()
                        return decoded == source.username + ":" + source.token
                    if value.startswith("Bearer "):
                        return value[7:] == source.token
                except (ValueError, UnicodeError):
                    pass
                return False

            def dispatch(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                kind = ("repo" if path == _META else "branch" if path == _BRANCH else
                        "upload-pack" if path == _REPO_PATH + "/git-upload-pack" else
                        "info-refs" if path == _REPO_PATH + "/info/refs" else "other")
                writer = kind in ("repo","branch") and self.headers.get("Authorization") == "token "+source.writer_token
                authenticated = writer or self.auth_ok()
                source.events.append({"method": self.command, "kind": kind,
                                      "authenticated": bool(authenticated)})
                if source.redirect_git and kind == "info-refs":
                    self.send_response(302)
                    self.send_header("Location", "/private/other.git/info/refs?service=git-upload-pack")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection","close")
                    self.end_headers()
                    return
                if not authenticated:
                    self.respond(401, b'{"message":"authentication required"}')
                    return
                if self.command == "GET" and path == _META:
                    body = {
                        "id": source.metadata_id if source.metadata_id is not None else repository_id,
                        "private": True, "full_name": "upiscium/ObsidianVault",
                        "clone_url": source.url, "default_branch": "main",
                        "permissions": {"pull": True, "push": bool(writer or source.writable), "admin": False},
                    }
                    self.respond(200, json.dumps(body).encode())
                    return
                if self.command == "GET" and path == _BRANCH:
                    branch_sha = source.metadata_sha or subprocess.check_output(
                        ["git", "--git-dir", str(source_bare), "rev-parse", "refs/heads/main"],
                        text=True, timeout=_TIMEOUT).strip()
                    self.respond(200, json.dumps({
                        "name": "main", "commit": {"id": branch_sha}
                    }).encode())
                    return
                if path == _REPO_PATH + "/info/refs" and self.command == "GET" and parsed.query == "service=git-upload-pack":
                    env = self.git_env("GET")
                    self.cgi(env, b"")
                    return
                if path == _REPO_PATH + "/git-upload-pack" and self.command == "POST":
                    try:
                        length = int(self.headers.get("Content-Length", ""))
                    except ValueError:
                        self.respond(400, b"")
                        return
                    if not 0 <= length <= _MAX_BODY:
                        self.respond(413, b"")
                        return
                    request_body = self.rfile.read(length)
                    if b"command=fetch" in request_body or b"want " in request_body:
                        source.events[-1]["kind"] = "fetch-pack"
                        if source.metadata_changes_after_fetch:
                            source.metadata_id=repository_id+1
                    self.cgi(self.git_env("POST"), request_body)
                    return
                # In particular, receive-pack and all unrecognized endpoints
                # are never delegated to Git.
                self.respond(404, b"")

            def git_env(self, method):
                return {
                    "PATH":os.environ["PATH"], "GIT_CONFIG_GLOBAL":"/dev/null", "GIT_CONFIG_NOSYSTEM":"1",
                    "GIT_PROJECT_ROOT": str(project_root),
                    "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": urllib.parse.urlsplit(self.path).path,
                    "REQUEST_METHOD": method, "QUERY_STRING":
                    "service=git-upload-pack" if method == "GET" else "",
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": self.headers.get("Content-Length", "0"),
                    "REMOTE_USER": source.username, "GIT_PROTOCOL":
                    self.headers.get("Git-Protocol", ""),
                }

            def cgi(self, env, body):
                try:
                    p = subprocess.run(["git", "http-backend"], input=body,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       env=env, timeout=_TIMEOUT, check=False)
                    if len(p.stdout) > _MAX_OUTPUT or p.returncode:
                        self.respond(502, b"")
                        return
                    headers, sep, content = p.stdout.partition(b"\r\n\r\n")
                    if not sep:
                        headers, sep, content = p.stdout.partition(b"\n\n")
                    status, ctype = 200, "application/octet-stream"
                    for line in headers.decode("latin1").splitlines():
                        if line.lower().startswith("status:"):
                            status = int(line.split(":", 1)[1].strip().split()[0])
                        elif line.lower().startswith("content-type:"):
                            ctype = line.split(":", 1)[1].strip()
                    self.respond(status, content, ctype)
                except subprocess.TimeoutExpired:
                    self.respond(504, b"")

            do_GET = dispatch
            do_POST = dispatch

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        source.url = f"https://127.0.0.1:{server.server_port}{_REPO_PATH}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield source
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=_TIMEOUT)
    finally:
        shutil.rmtree(certdir, ignore_errors=True)
