"""Drive the real served home in sandboxed Chromium without connecting the two private networks.

Only the five GET resources below cross a pair of inherited pipes. Browser
input cannot select a provider, fixture fault, identity, file or setup operation.
Run this module as a script only in the guarded role container (backend).
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import sys
import threading
from collections import Counter
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

PATHS = ("/", "/static/app.js", "/static/style.css", "/api/v1/status", "/api/v1/cleanup-status", "/favicon.ico")
STATUS, CLEANUP = PATHS[3:5]
LABELS = ("normal", "conflict", "mixed", "no_reply", "reconciled")


def backend():
    from test_309_dashboard_cleanup_wire import observed_home
    from test_321_handoff_uids import _guard
    _guard()

    def send(value):
        print(json.dumps(value, separators=(",", ":")), file=sys.__stdout__, flush=True)

    for label in LABELS:
        assert input() == "BEGIN"
        with redirect_stdout(sys.stderr), observed_home(label) as (port, _run, _path):
            send(label)
            for _ in range(60):
                path = input()
                if path == "END":
                    break
                if path not in PATHS:
                    raise ValueError("unrecognized fixture resource")
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", path)
                    res = conn.getresponse()
                    body = res.read(131073)
                    assert len(body) <= 131072
                    send([res.status, res.getheaders(), base64.b64encode(body).decode("ascii")])
                finally:
                    conn.close()
            else:
                raise AssertionError("too many browser requests")
        send("checked")  # only after checking live DAV, journal, attempts, handoff and files


@pytest.mark.skipif("OA309_BROWSER_RX" not in os.environ, reason="requires separate, disposable live fixture and sandboxed browser")
def test_live_home_open_refresh_reload_are_observations_only():
    from playwright.sync_api import expect, sync_playwright
    assert os.geteuid() != 0 and set(socket.if_nameindex()) == {(1, "lo")}
    assert all(int(line.split(":")[1], 16) == 0 for line in Path("/proc/self/status").read_text().splitlines()
               if line.startswith(("CapPrm:", "CapEff:")))
    lock = threading.Lock()
    received, seen = [], []
    fault = None
    with os.fdopen(int(os.environ["OA309_BROWSER_RX"]), "rb") as rx, os.fdopen(int(os.environ["OA309_BROWSER_TX"]), "wb") as tx:
        def exchange(command):
            with lock:
                tx.write(command.encode("ascii") + b"\n")
                tx.flush()
                return json.loads(rx.readline(200000))

        class Relay(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                received.append(self.path)
                if self.path not in PATHS:
                    self.send_error(404)
                    return
                status, headers, encoded = exchange(self.path)
                body = base64.b64decode(encoded, validate=True)
                # Explicit test-only network failure AFTER the real read,
                # preserving the other panel's actual independent response.
                if self.path == fault:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                self.send_response_only(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as proxy, sync_playwright() as pw:
            th = threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval":0.02})
            th.start()
            try:
                origin = f"http://127.0.0.1:{proxy.server_address[1]}"
                browser = pw.chromium.launch(executable_path=os.environ["OA309_CHROMIUM"], chromium_sandbox=True)
                print("Sandboxed Chromium", browser.version)
                context = browser.new_context(service_workers="block")
                context.on("request", lambda req: seen.append((req.method, req.url)))
                # No access to other origins (including other loopback servers).
                context.route("**/*", lambda route: route.continue_() if route.request.method == "GET" and
                              route.request.url in {origin + path for path in PATHS} else route.abort())
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                btn = page.locator("#refresh")
                cases = page.locator("#cleanup-cases article")

                def act(action):
                    before = Counter(received)
                    with page.expect_response(lambda r: r.url == origin+CLEANUP) as cleanup, \
                         page.expect_response(lambda r: r.url == origin+STATUS) as status:
                        if action == "open":
                            page.goto(origin + "/")
                        elif action == "reload":
                            page.reload()
                        else:
                            btn.click()
                    assert cleanup.value.status == (503 if fault == CLEANUP else 200)
                    assert status.value.status == (503 if fault == STATUS else 200)
                    expect(btn).to_be_enabled()
                    assert all(received.count(p) == before[p] + 1 for p in (CLEANUP, STATUS))

                for label in LABELS:
                    assert exchange("BEGIN") == label
                    for action in ("open", "refresh", "reload"):
                        act(action)
                        expect(page.locator("#pipeline-summary")).to_contain_text("Pre-reviewの既知障害なし")
                        for metric, value in (("Validation棄却（正常）","1"),("要対応エラー","0"),("Review待ち","0")):
                            expect(page.locator("#pipeline-details .metric").filter(has_text=metric).locator("strong")).to_have_text(value)
                        expect(page.locator("#services")).to_contain_text("直近成功")
                        expect(page.get_by_role("button")).to_have_count(1)
                        expect(cases).to_have_count({"normal":0, "mixed":2}.get(label,1))
                        if label == "normal":
                            expect(page.locator("#cleanup-summary")).to_have_text("観測した範囲に削除ジャーナルはありません")
                        else:
                            a = cases.filter(has=page.get_by_role("heading", name="a"*64, exact=True))
                            expect(a.locator("p")).to_have_count(4)
                            if label == "conflict":
                                expect(a.locator("p").nth(2)).to_have_text("Generation / 試行 1 / 競合停止（HTTP 412）")
                                expect(a).not_to_contain_text("照合待ち")
                            elif label == "mixed":
                                expect(a.locator("p").nth(1)).to_contain_text("Context / 試行 1 / 応答不明・照合待ち")
                                b = cases.filter(has=page.get_by_role("heading", name="b"*64, exact=True))
                                expect(b.locator("p").nth(1)).to_contain_text("Context / 試行 1 / 応答確認後に不在")
                            elif label == "no_reply":
                                expect(a.locator("p").nth(0)).to_contain_text("Input / 試行 1 / 応答記録なし・照合待ち")
                            else:
                                expect(a.locator("p").nth(1)).to_contain_text("Context / 試行 1 / 不確定応答後に不在（不在の原因・帰属は未確認）")
                    print("DOM_TRACE", label, json.dumps(cases.all_text_contents(), ensure_ascii=False))
                    if label == "conflict":
                        fault = STATUS
                        act("refresh")
                        expect(cases).to_have_count(1)
                        expect(cases).to_contain_text("競合停止（HTTP 412）")
                        expect(page.locator("#pipeline-details")).to_be_empty()
                        fault = CLEANUP
                        act("refresh")
                        expect(cases).to_have_count(0)
                        expect(page.locator("#cleanup-summary")).to_contain_text("現在の状態は未確認")
                        expect(page.locator("#pipeline-summary")).to_contain_text("Pre-reviewの既知障害なし")
                        fault = None
                    assert exchange("END") == "checked"
                context.close()
                browser.close()
                assert not errors and all(m == "GET" and url in {origin + p for p in PATHS} for m, url in seen)
                assert received.count(CLEANUP) == received.count(STATUS) == len(LABELS)*3 + 2
                print("BROWSER_REQUESTS", json.dumps(Counter(received), sort_keys=True))
            finally:
                proxy.shutdown()
                th.join(timeout=5)


if __name__ == "__main__":
    backend()
