"""No live credentials, provider calls or Vault data in this server test."""
import http.client
import json
import re
import threading
from contextlib import contextmanager

import pytest

from obsidian_automation.three_services_server import make_server


class StubJob:
    def __init__(self, name):
        self.name = name
        self.settings_value = {"enabled": False, "configured": True,
                               "interval_seconds": 3600, "next_due": None,
                               "source_bound": True}
        self.receipt = None

    def status(self):
        return {"version": 1, "job": self.name,
                "settings": self.settings_value, "last_run": self.receipt}

    def settings(self):
        return self.settings_value

    def update(self, payload):
        self.settings_value["enabled"] = payload["enabled"]
        self.settings_value["interval_seconds"] = payload["interval_seconds"]
        return self.settings_value

    def submit(self, request_id):
        self.receipt = {"run_id": "f" * 32, "request_id": request_id,
                        "status": "queued"}
        return "accepted", self.receipt

    def run(self, run_id):
        return self.receipt if run_id == "f" * 32 else None


def request(port, method, path, *, payload=None, csrf=None, origin=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    headers = {}
    if origin is not None:
        headers["Origin"] = origin
    if csrf is not None:
        headers["X-Obsidian-CSRF"] = csrf
    body = None
    if payload is not None:
        body = json.dumps(payload)
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=headers)
    result = conn.getresponse()
    code, data = result.status, result.read()
    conn.close()
    return code, data


def test_only_three_services_exposed_and_origin_csrf_required():
    with make_server(port=0, bind_address="127.0.0.1") as server:
        server.snapshot_job = StubJob("vault_snapshot")
        server.daily_job = StubJob("github_daily_preview")
        server.core_promotion_job = StubJob("core_promotion")
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            code, body = request(port, "GET", "/admin/")
            assert code == 200
            assert body.count(b' class="service"') == 3
            assert b"Vault Formatter" not in body
            assert b"ChatGPT" not in body
            assert b"AI Knowledge" not in body
            for path in ("/admin/api/v1/formatter", "/admin/api/v1/b3/observer",
                         "/admin/api/v1/workflows", "/admin/api/v1/status",
                         "/admin/api/v1/operation-capabilities",
                         "/workflow-control"):
                assert request(port, "GET", path)[0] == 404
            for path in ("/admin/api/v1/snapshot", "/admin/api/v1/daily", "/admin/api/v1/core-promotion"):
                assert request(port, "GET", path)[0] == 200
            host = "http://127.0.0.1:" + str(port)
            change = {"enabled": True, "interval_seconds": 3600,
                      "source_name": "nextcloud", "destination_name": "gitea"}
            assert request(port, "POST", "/admin/api/v1/snapshot/settings",
                           payload=change, origin=host)[0] == 403
            session = json.loads(request(port, "GET", "/admin/api/v1/session")[1])
            assert request(port, "POST", "/admin/api/v1/snapshot/settings",
                           payload=change, csrf=session["csrf"],
                           origin="http://evil.test")[0] == 403
            # Wrong Origin did not consume token; correct request does.
            code, body = request(port, "POST", "/admin/api/v1/snapshot/settings",
                                 payload=change, csrf=session["csrf"], origin=host)
            assert code == 200
            assert json.loads(body)["enabled"] is True
            assert request(port, "POST", "/admin/api/v1/snapshot/settings",
                           payload=change, csrf=session["csrf"], origin=host)[0] == 403
            assert request(port, "HEAD", "/admin/api/v1/status")[0] == 405
            assert request(port, "POST", "/admin/api/v1/formatter/settings",
                           payload=change, origin=host)[0] == 405
        finally:
            server.shutdown()
            thread.join(timeout=3)


def raw(port, method, path, headers=(), body=b""):
    """A request with exact headers; returns status, headers and body."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    conn.putrequest(method, path, skip_host=True)
    for name, value in (("Content-Length", str(len(body))), *headers):
        conn.putheader(name, value)
    conn.endheaders(body)
    response = conn.getresponse()
    result = response.status, dict(response.getheaders()), response.read()
    conn.close()
    return result


@contextmanager
def running(**options):
    with make_server(port=0, bind_address="127.0.0.1", **options) as server:
        server.snapshot_job = StubJob("vault_snapshot")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_the_old_address_redirects_and_only_health_answers_outside_the_prefix():
    with running() as port:
        host = ("Host", f"127.0.0.1:{port}")
        for path in ("/", "/admin"):
            status, headers, body = raw(port, "GET", path, [host])
            assert (status, headers["Location"], body) == (302, "/admin/", b"")
            assert headers["Cache-Control"] == "no-store"  # must not outlive a rollback
            assert raw(port, "GET", path, [("Host", "evil.example")])[0] == 403
        old = raw(port, "GET", "/api/v1/health", [host])
        assert old[0] == 200 and old[2] == raw(port, "GET", "/admin/api/v1/health", [host])[2]
        for path in ("/api/v1/session", "/api/v1/snapshot", "/api/v1/daily/connections",
                     "/static/three-services.js", "/static/health.js", "/administrator",
                     "/admin/admin/", "/admin//", "//admin/", "/admin/webdav/",
                     "/api/v1/health/", "//api/v1/health", "/?x=1"):
            assert raw(port, "GET", path, [host])[0] == 404, path
        for path in ("/", "/admin/", "/api/v1/health", "/api/v1/snapshot/runs",
                     "//admin/api/v1/snapshot/runs"):
            assert raw(port, "POST", path, [host])[0] == 405, path


def test_every_address_in_the_page_and_scripts_is_under_the_prefix():
    with running() as port:
        page = request(port, "GET", "/admin/")[1].decode()
        links = re.findall(r'(?:href|src)="(/[^"]+)"', page)
        links.remove("/admin/webdav/")
        assert len(links) == 8
        for link in links:
            code, body = request(port, "GET", link)
            assert code == 200 and link.startswith(("/admin/static/", "/admin/look/"))
            assert body.count(b'"/api/v1/') == 0


def test_the_look_is_served_with_its_fonts_and_nothing_else():
    with running() as port:
        for name in ("mincho-headings", "digits-500", "digits-700"):
            code, headers, body = raw(port, "GET", f"/admin/look/fonts/{name}.woff2",
                                      [("Host", f"127.0.0.1:{port}")])
            assert code == 200 and body[:4] == b"wOF2"
            assert dict(headers)["Content-Type"] == "font/woff2"
            assert "font-src 'self'" in dict(headers)["Content-Security-Policy"]
        for name in ("__init__.py", "fonts/OFL-BarlowCondensed.txt"):
            assert raw(port, "GET", f"/admin/look/{name}", [("Host", f"127.0.0.1:{port}")])[0] == 404


def test_a_proxied_name_needs_its_own_https_origin():
    name = "vault.example"
    payload = json.dumps({"request_id": "a" * 32}).encode()

    def run(port, host, origin):
        token = json.loads(raw(port, "GET", "/admin/api/v1/session", [("Host", host)])[2])["csrf"]
        return raw(port, "POST", "/admin/api/v1/snapshot/runs", [
            ("Host", host), *([("Origin", origin)] if origin else []),
            ("X-Obsidian-CSRF", token), ("Content-Type", "application/json")], payload)[0]

    with running() as port:
        assert raw(port, "GET", "/admin/", [("Host", name)])[0] == 403  # off by default
    with running(allowed_hosts=[name]) as port:
        assert run(port, name, f"https://{name}") == 202
        for origin in (None, "null", f"http://{name}", "https://evil.example",
                       f"http://127.0.0.1:{port}"):
            assert run(port, name, origin) == 403, origin
        # The bound address keeps its own rule and does not accept the proxied name's Origin.
        assert run(port, f"127.0.0.1:{port}", f"http://127.0.0.1:{port}") == 202
        assert run(port, f"127.0.0.1:{port}", f"https://{name}") == 403
        assert raw(port, "GET", "/admin/", [("Host", "other.example")])[0] == 403


@pytest.mark.parametrize("hosts", [[""], ["Vault.example"], ["https://vault.example"], ["*"],
                                   ["vault.example/"], ["vault.example\n"], "vault.example"])
def test_an_allowed_host_that_can_never_match_is_refused_at_the_start(hosts):
    with pytest.raises(ValueError, match="invalid_allowed_host"):
        make_server(port=0, allowed_hosts=hosts)


def test_the_webdav_account_link_is_hidden_unless_enabled():
    hidden = b'href="/admin/webdav/" hidden>'
    with running() as port:
        assert hidden in request(port, "GET", "/admin/")[1]
    with running(webdav_admin_link=True) as port:
        page = request(port, "GET", "/admin/")[1]
        assert hidden not in page and b'href="/admin/webdav/">' in page


def test_core_promotion_run_admission_is_not_false_success():
    with make_server(port=0, bind_address="127.0.0.1") as server:
        server.core_promotion_job = StubJob("core_promotion")
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            session = json.loads(request(port, "GET", "/admin/api/v1/session")[1])
            code, body = request(
                port, "POST", "/admin/api/v1/core-promotion/runs",
                payload={"request_id": "a" * 32}, csrf=session["csrf"],
                origin="http://127.0.0.1:" + str(port))
            assert code == 202
            response = json.loads(body)
            assert response["outcome"] == "accepted"
            assert "status" not in response
            run = json.loads(request(
                port, "GET", "/admin/api/v1/core-promotion/runs/" + response["run_id"])[1])
            assert run["status"] == "queued"
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_wildcard_and_non_rfc1918_bind_addresses_refused():
    import pytest

    for address in ("0.0.0.0", "169.254.1.1", "100.64.0.1",
                    "224.0.0.1", "255.255.255.255", "::", "::1"):
        with pytest.raises(ValueError):
            make_server(port=0, bind_address=address)


def test_incomplete_headers_release_all_handler_slots_after_absolute_deadline():
    """16 slow connections must not indefinitely deny a new operator request."""
    import socket
    import time

    with make_server(port=0, bind_address="127.0.0.1") as server:
        port = server.server_port
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        clients = []
        try:
            for _ in range(16):
                sock = socket.create_connection(("127.0.0.1", port), timeout=3)
                sock.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1")
                clients.append(sock)
            # Total monotonic header timeout, not reset by each byte.
            for _ in range(5):
                time.sleep(0.5)
                for sock in clients:
                    try:
                        sock.send(b"x")
                    except OSError:
                        pass
            # The stalled requests have expired; a new client can enter.
            code, data = request(port, "GET", "/admin/api/v1/session")
            assert code == 200
            assert isinstance(json.loads(data)["csrf"], str)
        finally:
            for sock in clients:
                sock.close()
            server.shutdown()
            worker.join(timeout=3)
