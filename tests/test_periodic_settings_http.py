"""Fixed Dashboard routes. The real controller and served panel are exercised in test_periodic_schedule_app."""
import http.client
import json
import threading

from obsidian_automation.admin_dashboard import make_server
from obsidian_automation.note_mode_settings import SettingsConflict, SettingsUnavailable


class Settings:
    def __init__(self):
        self.saved = []

    def read(self):
        return {
            "version": 1, "feature": "periodic", "timezone": "Asia/Tokyo",
            "revision": "a" * 64, "mode": "off", "effective_mode": "off",
            "source_state": "available", "can_dry_run": True,
            "can_enable_on": False, "anchor_local_time": "00:00",
            "interval_seconds": 3600, "next_due_at": None,
            "last_attempted": None, "last_verified": None,
        }

    def save(self, parsed_payload):
        self.saved.append(parsed_payload)
        return {**self.read(), "mode": parsed_payload["mode"]}


class Dashboard:
    def __init__(self, periodic_settings=None):
        self.server = make_server(port=0, periodic_settings=periodic_settings)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        headers = {"Host": f"127.0.0.1:{self.server.server_port}", **(headers or {})}
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Origin", f"http://127.0.0.1:{self.server.server_port}")
            headers.setdefault("Sec-Fetch-Site", "same-origin")
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        result = response.status, response.read()
        conn.close()
        return result

    def csrf(self):
        status, body = self.request("GET", "/api/v1/operation-session")
        assert status == 200
        return json.loads(body)["csrf_token"]


def payload(revision="a" * 64, **changes):
    return json.dumps({
        "revision": revision, "mode": "off",
        "anchor_local_time": "00:00", "interval_seconds": 3600,
        **changes,
    }).encode()


def test_periodic_settings_loopback_read_write_is_fixed_and_no_effect():
    controller = Settings()
    app = Dashboard(controller)
    try:
        status, body = app.request("GET", "/api/v1/periodic/settings")
        assert status == 200
        view = json.loads(body)
        assert view["revision"] == "a" * 64
        assert view["last_attempted"] is view["last_verified"] is None
        assert view["can_enable_on"] is False
        token = app.csrf()
        status, body = app.request("POST", "/api/v1/periodic/settings", payload(),
                                   {"X-Obsidian-CSRF": token})
        assert status == 200
        assert len(controller.saved) == 1
        assert controller.saved[0]["mode"] == "off"
        assert controller.saved[0]["revision"] == "a" * 64
        assert controller.saved[0]["interval_seconds"] == 3600
        assert app.request("POST", "/api/v1/periodic/runs", b"{}")[0] == 405
        assert app.request("GET", "/static/periodic-settings.js")[0] == 200
    finally:
        app.close()


def test_periodic_settings_rejects_invalid_missing_and_extra_payload():
    app = Dashboard(Settings())
    try:
        for raw in (
            b"{", b'{"revision":"' + b"a" * 64 + b'"}',
            payload(extra="unexpected"), payload(mode="bad"),
            payload(qualified_scope=True), payload(date_jst="1999-01-01"),
            payload(request_id="b"*32), payload(scope="b"*64),
        ):
            token = app.csrf()
            status, _ = app.request("POST", "/api/v1/periodic/settings", raw,
                                    {"X-Obsidian-CSRF": token})
            assert status == 400
        assert not app.server.periodic_settings.saved
    finally:
        app.close()


def test_periodic_settings_bounds_body_and_requires_security_headers_and_single_use_csrf():
    controller = Settings()
    app = Dashboard(controller)
    try:
        csrf = app.csrf()
        status, _ = app.request("POST", "/api/v1/periodic/settings", b" " * 4097,
                                {"X-Obsidian-CSRF": csrf})
        assert status == 400
        csrf = app.csrf()
        status, _ = app.request("POST", "/api/v1/periodic/settings", payload(),
                                {"X-Obsidian-CSRF": csrf, "Origin": "https://evil.invalid"})
        assert status == 403
        assert app.request("GET", "/api/v1/periodic/settings", headers={"Host":"example.invalid"})[0] == 403
        # Bad Origin is rejected before consuming CSRF. A malformed body on the
        # correct Origin *does* consume the one-use token, but can't change state.
        assert app.request("POST", "/api/v1/periodic/settings", b"{", {"X-Obsidian-CSRF": csrf})[0] == 400
        status, _ = app.request("POST", "/api/v1/periodic/settings", payload(),
                                {"X-Obsidian-CSRF": csrf})
        assert status == 403
        assert controller.saved == []
        for alias in ("//api/v1/periodic/settings", "/api/v1/periodic/settings/", "/api/v1/periodic/settings?x=1"):
            assert app.request("GET", alias)[0] == 404
            assert app.request("POST", alias, payload())[0] == 405
    finally:
        app.close()


def test_periodic_settings_disabled_is_hidden_404_and_post_405():
    app = Dashboard()
    try:
        assert app.request("GET", "/api/v1/periodic/settings")[0] == 404
        assert app.request("HEAD", "/static/periodic-settings.js")[0] == 404
        assert b'id="periodic-settings-load"' not in app.request("GET", "/")[1]
        assert app.request("POST", "/api/v1/periodic/settings", payload())[0] == 405  # even without CSRF
    finally:
        app.close()


def test_periodic_settings_conflict_and_unavailable_are_sanitized():
    class Conflict(Settings):
        def save(self, parsed_payload):
            raise SettingsConflict("jobs_busy:private detail")

    class Unavailable(Settings):
        def save(self, parsed_payload):
            raise SettingsUnavailable("secret filesystem path")

    for controller, expected, forbidden in (
        (Conflict(), 409, b"private detail"),
        (Unavailable(), 503, b"secret filesystem path"),
    ):
        app = Dashboard(controller)
        try:
            token = app.csrf()
            status, body = app.request("POST", "/api/v1/periodic/settings", payload(),
                                       {"X-Obsidian-CSRF": token})
            assert status == expected
            assert forbidden not in body
            if expected == 409:
                assert json.loads(body) == {"error": "settings_conflict"}
        finally:
            app.close()
