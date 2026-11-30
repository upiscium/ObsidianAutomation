"""HTTP contract tests for the read-only dashboard."""
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

import pytest

from obsidian_automation.admin_dashboard import make_server
from obsidian_automation import admin_dashboard as app
from test_admin_dashboard import response, serving


class DashboardHTTPTests(unittest.TestCase):
    def setUp(self):
        self.server = make_server(port=0, observer=lambda: [], ai_observer=lambda: {})
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval":0.01}, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port)
        conn.request(method, path, headers={"Host": f"127.0.0.1:{self.port}", **(headers or {})})
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return result

    def test_disabled_cleanup_is_safe_and_uncached(self):
        status, headers, body = self.request("GET", "/api/v1/cleanup-status")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn(b'"freshness":"disabled"', body)

    def test_head_and_method_rejection(self):
        self.assertEqual(self.request("HEAD", "/api/v1/cleanup-status")[0], 200)
        self.assertEqual(self.request("POST", "/api/v1/cleanup-status")[0], 405)

    def test_origin_rejected(self):
        self.assertEqual(self.request("GET", "/", {"Origin": "https://example.invalid"})[0], 403)

    def test_fixed_path_and_query_not_accepted(self):
        self.assertEqual(self.request("GET", "/api/v1/cleanup-status?path=/etc/passwd")[0], 404)


@pytest.mark.parametrize("args", [
    ["--cleanup-status-file","/fixture/cleanup-status.json"], ["--cleanup-sync-uid","10012"],
    ["--cleanup-status-file","relative/cleanup-status.json","--cleanup-sync-uid","10012"],
    ["--cleanup-status-file","/a/../b/cleanup-status.json","--cleanup-sync-uid","10012"],
    ["--cleanup-status-file","/fixture/other.json","--cleanup-sync-uid","10012"],
    ["--cleanup-status-file","/fixture/cleanup-status.json","--cleanup-sync-uid","0"],
])
def test_cli_invalid_config_is_rejected_before_listen(monkeypatch,args):
    monkeypatch.setattr(app,"ThreadingHTTPServer",lambda *a: pytest.fail("unexpected bind"))
    with pytest.raises(SystemExit) as err:
        app.main(args)
    assert err.value.code == 2


def test_same_role_or_bool_never_opens_configured_server(monkeypatch):
    monkeypatch.setattr(app,"ThreadingHTTPServer",lambda *a: pytest.fail("unexpected bind"))
    monkeypatch.setattr(app,"unprivileged_uid",lambda:10012)
    for bad in (True,10012,0xffffffff):
        with pytest.raises(ValueError):
            make_server(port=0, cleanup_status_file=Path("/fixture/cleanup-status.json"), cleanup_sync_uid=bad)


def test_observers_are_independent_even_on_exception(monkeypatch):
    calls = []
    def fails(**_):
        calls.append("cleanup")
        raise OSError("fixture-only internal details")
    monkeypatch.setattr(app,"load_cleanup_status",fails)
    with serving(lambda: calls.append("systemd") or []) as server:
        assert response(server,path="/api/v1/status")[0] == 200
        assert calls == ["systemd"]
        code,_,raw = response(server,path="/api/v1/cleanup-status")
        assert code == 503 and b"internal details" not in raw and b'"cases":[]' in raw
        assert calls == ["systemd","cleanup"]
        for method in ("POST","PUT","PATCH","DELETE","OPTIONS"):
            assert response(server,method=method,path="/api/v1/cleanup-status")[0] == 405
        assert calls == ["systemd","cleanup"]
