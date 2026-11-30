"""Frozen Project Status requests on disposable DAV, producer file and real Status HTTP.

Only the fixed service location/identity and TLS connection destination are
substituted. The normal queue, Writer, framing, CAS, receipt persistence and
Dashboard paths run. Nothing retries a request on behalf of the caller.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import shutil
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from obsidian_automation import core_promotion_transport as wire
from obsidian_automation import github_project_status_worker as worker
from obsidian_automation import github_status_request_file as store
from obsidian_automation.github_project_status_mutation import parse_watcher_proposal
from obsidian_automation.github_project_status_queue import enqueue_proposal
from test_316_publication_chain import console
from test_admin_dashboard import response
from test_github_b3_job import PROJECT, REPO, _project
from test_github_project_status_local_pipeline import _prepare_worker_dirs, _proposal_bytes


@pytest.fixture
def lab(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("requires an ordinary non-root Writer and Dashboard")
    queue, results, state, password = _prepare_worker_dirs(tmp_path)
    monkeypatch.setattr(worker, "EXPECTED_STATE_ROOT", state)
    monkeypatch.setattr(store, "_identity", lambda: (os.geteuid(), os.getegid()))
    monkeypatch.setattr(store, "_open_directory", lambda *_: os.open(results, os.O_RDONLY | os.O_DIRECTORY))
    base = "https://fixture.invalid/vault"
    target = "/vault/" + PROJECT
    original = _project("planning")
    dav = SimpleNamespace(content=original, etag='"v0"', writes=0, calls=[],
                          fail_next_get=False, pause_next_get=False, reject_next_put=None,
                          short_after_put=False, short=False, applied_without_ack=False,
                          pause=threading.Event(), release=threading.Event())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, code, data=b"", *, short=False):
            self.send_response(code)
            self.send_header("ETag", dav.etag)
            if code != 204:
                self.send_header("Content-Length", str(len(data) + int(short)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            assert self.path == target and self.headers.get("Accept") == "text/markdown"
            status = 503 if dav.fail_next_get else 200
            dav.calls.append(("GET", status))
            dav.fail_next_get = False
            if dav.pause_next_get:
                dav.pause_next_get = False
                dav.pause.set()
                assert dav.release.wait(20), "worker not released"
            self.reply(status, dav.content if status == 200 else b"", short=dav.short)
            dav.short = False

        def do_PUT(self):
            assert self.path == target and self.headers["If-Match"] == dav.etag
            body = self.rfile.read(int(self.headers["Content-Length"]))
            status = dav.reject_next_put or 204
            dav.calls.append(("PUT", status))
            dav.reject_next_put = None
            if status == 204 or (status == 503 and dav.applied_without_ack):
                dav.content = body
                dav.writes += 1
                dav.etag = f'"v{dav.writes}"'
                dav.short = dav.short_after_put
            self.reply(status)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        def local_connection(parsed, *, timeout):
            assert parsed.netloc == "fixture.invalid" and parsed.scheme == "https"
            return http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)
        monkeypatch.setattr(wire, "_connection", local_connection)

        def run(*, enabled=True, username="fixture-writer"):
            return worker.run_worker(request_dir=queue, result_dir=results, state_root=state,
                                     base_url=base, username=username, password_file=password,
                                     timeout=25, record_request_incidents=enabled, stdout=io.StringIO(), stderr=io.StringIO())

        a = parse_watcher_proposal(_proposal_bytes())
        # Same note, same repo/account, distinct immutable request. Sort B just
        # after A so one real worker scan can fail A and still succeed at B.
        for n in range(1, 2001):
            b = parse_watcher_proposal(_proposal_bytes(current_status="planning", proposed_status="running",
                                                      open_issues=[n]))
            if a.sha256 < b.sha256:
                break
        else:
            pytest.fail("fixture needs two ordered request hashes")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            yield SimpleNamespace(a=a, b=b, dav=dav, original=original, queue=queue, results=results,
                                  run=run, enqueue=lambda p: enqueue_proposal(queue, p))
        finally:
            dav.release.set()
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


@contextmanager
def history_console():
    with console(request_history_observer=store.read_request_history, publication_observer=lambda: None) as app:
        yield app


def new_epoch(app):
    with app.status_singleflight._lock:
        app.status_singleflight._expires = 0


def status(app, lab):
    calls = list(lab.dav.calls)
    new_epoch(app)
    code, _, raw = response(app)
    assert code == 200
    payload = json.loads(raw)
    assert payload["services"][0]["latest_execution"] == "succeeded"
    p = payload["github_pipeline"]
    assert p["active_incident"] == p["retrying"] == "unknown"
    assert p["last_verified_pipeline_success"] is None and p["public_projection"]["last_verified_success"] is None
    assert all(x.encode() not in raw for x in (PROJECT,REPO,lab.a.sha256,lab.b.sha256,"fixture.invalid","fixture-writer"))
    assert lab.dav.calls == calls
    return p["status_requests"]


def exercise(lab, observe):
    path, _ = lab.enqueue(lab.a)
    original_request = path.read_bytes()
    assert original_request == lab.a.canonical_bytes
    lab.dav.fail_next_get = True
    assert lab.run() == 1
    first = observe("first")
    a, = first["unresolved"]
    t1 = a["first_failed_at"]
    assert a["phase"] == "unresolved" and t1 == a["last_failed_at"] and a["last_retry_started_at"] is None
    assert first["recovered"] == [] and first["last_verified_success_at"] is None
    # Another scheduled/manual invocation; neither the observer nor the Dashboard sends one.
    lab.enqueue(lab.b)
    lab.dav.fail_next_get = True
    assert lab.run() == 1
    separate = observe("other")
    b_success = separate["last_verified_success_at"]
    ep, = separate["unresolved"]
    t2 = ep["last_failed_at"]
    assert t1 == ep["first_failed_at"] < ep["last_retry_started_at"] <= t2 < b_success
    assert ep["phase"] == "unresolved" and separate["recovered"] == []
    assert lab.dav.calls == [("GET",503),("GET",503),("GET",200),("PUT",204),("GET",200)]
    assert lab.dav.content == _project("running") and path.read_bytes() == original_request
    # Observe the third invocation *while it is actually in the retry's first GET*.
    lab.dav.pause_next_get = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(lab.run)
        try:
            assert lab.dav.pause.wait(5)
            during = observe("retry")
            open_retry, = during["unresolved"]
            t3 = open_retry["last_retry_started_at"]
            assert open_retry["phase"] == "retry_started" and t3 > b_success
            assert open_retry["last_failed_at"] == t2 and during["last_verified_success_at"] == b_success
        finally:
            lab.dav.release.set()
        assert running.result(timeout=5) == 0
    final = observe("recovered")
    recovered, = final["recovered"]
    assert final["unresolved"] == [] and recovered["phase"] == "recovered"
    assert recovered["first_failed_at"] == t1 and recovered["last_failed_at"] == t2
    assert t3 == recovered["last_retry_started_at"] <= recovered["recovered_at"] == final["last_verified_success_at"]
    assert lab.dav.content == lab.original  # all other human-authored bytes survived both conditional writes
    assert lab.dav.calls[-3:] == [("GET",200),("PUT",204),("GET",200)]
    assert len(lab.dav.calls) == 8 and lab.dav.writes == 2
    assert path.read_bytes() == original_request
    return final


def test_same_request_fail_retry_readback_not_neighbor_success(lab):
    with history_console() as app:
        assert status(app,lab)["coverage"] == "unknown"
        final = exercise(lab, lambda phase: status(app,lab))
    # Both jobs now have terminal artifacts. Re-scan reads only those, not
    # the provider; the fixed history file and its recovery time remain intact.
    leaf = lab.results / store._LEAF
    saved, before = leaf.read_bytes(), list(lab.dav.calls)
    assert lab.run() == 0 and leaf.read_bytes() == saved and lab.dav.calls == before
    with history_console() as restarted:
        assert status(restarted,lab) == final
    print(json.dumps({"phase":"after_restart", "verified_recovery":final["recovered"][0],
                      "wire":before, "replay_extra_dav":len(lab.dav.calls)-len(before)}))


@pytest.mark.parametrize("terminal,phase,reason", [
    ("no_change","no_change","failed"), (401,"rejected","authority_rejected"),
    (403,"rejected","authority_rejected"), (412,"rejected","cas_conflict"),
    ("short","unresolved","failed"), ("short_before","unresolved","failed"),
])
def test_non_recoveries_do_not_close_the_episode(lab, terminal, phase, reason):
    lab.enqueue(lab.a)
    lab.dav.fail_next_get = True
    assert lab.run() == 1
    if terminal != "no_change":
        lab.dav.content = _project("running")
    if terminal == "short":
        lab.dav.short_after_put = True
    elif terminal == "short_before":
        lab.dav.short = True
    elif type(terminal) is int:
        lab.dav.reject_next_put = terminal
    assert lab.run() == 0
    with history_console() as app:
        view = status(app, lab)
    assert view["last_verified_success_at"] is None and not view["recovered"]
    ep, = view["unresolved"]
    assert ep["phase"] == phase and ep["reason"] == reason and ep["recovered_at"] is None
    if terminal in ("short", "short_before", "no_change"):
        # Incomplete final representation or no PUT: even a successful worker
        # receipt is not an observed exact-write recovery for the failed request.
        assert ep["last_failed_at"] == ep["first_failed_at"]
    if type(terminal) is int:
        assert lab.dav.calls[-1] == ("PUT",terminal)
        assert ep["last_failed_at"] > ep["first_failed_at"]
    n = len(lab.dav.calls)
    assert lab.run() == 0 and len(lab.dav.calls) == n


def test_disabled_observation_adds_no_status_state(lab):
    lab.enqueue(lab.a)
    lab.dav.content = _project("running")
    assert lab.run(enabled=False) == 0 and lab.dav.writes == 1
    assert not (lab.results / store._LEAF).exists()
    with history_console() as app:
        assert status(app, lab)["coverage"] == "unknown"


def test_same_sha_with_a_different_account_is_not_the_failed_request(lab):
    lab.enqueue(lab.a)
    lab.dav.fail_next_get = True
    assert lab.run() == 1
    lab.dav.content = _project("running")
    assert lab.run(username="replacement-account") == 0
    with history_console() as app:
        v = status(app, lab)
    (unresolved,) = v["unresolved"]
    assert v["last_verified_success_at"] and not v["recovered"]
    assert unresolved["phase"] == "unresolved" and unresolved["last_retry_started_at"] is None


def test_ambiguous_put_only_recovers_after_exact_readback_for_this_retry(lab):
    lab.enqueue(lab.a)
    lab.dav.fail_next_get = True
    assert lab.run() == 1
    lab.dav.content = _project("running")
    lab.dav.reject_next_put = 503
    lab.dav.applied_without_ack = True
    assert lab.run() == 0
    assert lab.dav.calls == [("GET",503),("GET",200),("PUT",503),("GET",200)]
    receipt = json.loads((lab.results/(lab.a.sha256+".github-status.transport-result.json")).read_bytes())
    assert receipt["outcome"] == "recovered"
    with history_console() as app:
        v = status(app,lab)
    assert v["unresolved"] == [] and v["recovered"][0]["recovered_at"] == v["last_verified_success_at"]


def test_unrecordable_history_does_not_authorize_or_repeat_any_writer_action(lab):
    leaf = lab.results/store._LEAF
    leaf.write_bytes(b"invalid")
    leaf.chmod(0o640)
    lab.enqueue(lab.a)
    lab.dav.content = _project("running")
    assert lab.run() == 0 and lab.dav.writes == 1
    assert lab.run() == 0 and len(lab.dav.calls) == 3 and leaf.read_bytes() == b"invalid"
    with history_console() as app:
        assert status(app,lab)["coverage"] == "unknown"


@pytest.mark.skipif(not os.environ.get("OA316_CHROMIUM"), reason="set OA316_CHROMIUM for the served-home test")
def test_served_home_keeps_failed_request_until_its_own_verified_retry(lab):
    from playwright.sync_api import sync_playwright, expect
    with history_console() as app, sync_playwright() as pw:
        origin = f"http://127.0.0.1:{app.server_port}"
        chrome = shutil.which(os.environ["OA316_CHROMIUM"])
        assert chrome
        browser = pw.chromium.launch(executable_path=chrome, chromium_sandbox=True)
        with browser.new_context(service_workers="block") as ctx:
            paths = []
            def gate(route):
                parsed = urlsplit(route.request.url)
                assert parsed.scheme == "http" and parsed.netloc == f"127.0.0.1:{app.server_port}"
                assert route.request.method == "GET"
                paths.append(parsed.path)
                route.continue_()
            ctx.route("**/*",gate)
            page = ctx.new_page()
            url = origin + "/api/v1/status"
            with page.expect_response(url):
                page.goto(origin+"/",wait_until="commit")
            pane = page.locator("#github-request-open")
            history = page.locator("#github-request-recovered")
            expect(page.locator("#github-request-status")).to_contain_text("未確認")
            def observe(phase):
                n = len(lab.dav.calls)
                new_epoch(app)
                with page.expect_response(url) as got:
                    page.locator("#manager-refresh").click()
                view = got.value.json()["github_pipeline"]["status_requests"]
                open_rows = view["unresolved"]
                ep, = open_rows or view["recovered"]
                target = pane if open_rows else history
                expect(target).to_contain_text(ep["first_failed_at"])
                expect(target).to_contain_text(ep["last_failed_at"])
                if phase in ("retry","recovered"):
                    expect(target).to_contain_text(ep["last_retry_started_at"])
                if phase == "other":
                    expect(page.locator("#github-request-status")).to_contain_text(view["last_verified_success_at"])
                    expect(history).not_to_contain_text(ep["first_failed_at"])
                if phase == "recovered":
                    expect(history).to_contain_text(ep["recovered_at"])
                    expect(pane).not_to_contain_text(ep["first_failed_at"])
                assert len(lab.dav.calls) == n
                return view
            exercise(lab,observe)
            assert paths.count("/api/v1/status") == 5
            print(json.dumps({"browser":browser.version,"status_gets":paths.count("/api/v1/status"),
                              "final_open":pane.inner_text(),"recovery":history.inner_text()}, ensure_ascii=False))
        browser.close()
