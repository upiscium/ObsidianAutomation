"""Two requests, one JST Daily: use the real B4 Job, Standard CAS and section Writer.

Only the GitHub source, temporary service settings and TLS destination are
fixtures. No production Vault, credential, GitHub API, scheduler or model.
"""
from contextlib import contextmanager
from hashlib import sha256
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from obsidian_automation import core_promotion_transport as wire
from obsidian_automation import github_daily_standard_source as standard
from obsidian_automation.github_daily_deterministic_writer import publish_verified_daily
from obsidian_automation.github_daily_job import DailyJob
from obsidian_automation.github_daily_runonce import run_once
from obsidian_automation.github_daily_standard_source import read_standard_digest
from test_316_publication_chain import console
from test_admin_dashboard import response
from test_github_daily_deterministic_writer import DAY, EXPECTED_URL, JST_YESTERDAY, ORIGINAL, previous_jst_preview
from test_github_daily_source_route import _FakeClient


A, B, C = "a"*32, "b"*32, "c"*32  # request IDs, not the server-issued run IDs
EDITED = ORIGINAL.replace(b"Keep this section exactly.", "手編集を残す。".encode())


@pytest.fixture
def b4(previous_jst_preview, tmp_path, monkeypatch):
    shared, setup, seed = previous_jst_preview
    lab = SimpleNamespace(content=ORIGINAL, etag='"old"', calls=[], written=[], previews=[], outputs=[], cas_reads=[],
                          different=False, arrived=threading.Event(), release=threading.Event(), pause=False)
    path = urlsplit(EXPECTED_URL).path
    read_object = standard._read
    def count_verified_read(stage_dir, name, expected_sha, maximum):
        data = read_object(stage_dir, name, expected_sha, maximum)
        lab.cas_reads.append((stage_dir.name, expected_sha))
        return data
    monkeypatch.setattr(standard, "_read", count_verified_read)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, code, body):
            self.send_response(code)
            self.send_header("ETag", lab.etag)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            assert self.path == path and self.headers["Accept"] == "text/markdown"
            lab.calls.append(("GET", 200))
            if lab.pause:
                lab.pause = False
                lab.arrived.set()
                assert lab.release.wait(15)
            self.reply(200, lab.content)

        def do_PUT(self):
            assert self.path == path and self.headers["If-Match"] == lab.etag
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if lab.etag == '"old"':
                # A loses the precondition to an edit outside Project Progress.
                lab.content, lab.etag = EDITED, '"edited"'
                lab.calls.append(("PUT", 412))
                self.reply(412, b"")
            else:
                # B takes effect, but the response alone cannot prove that.
                assert lab.etag == '"edited"'
                lab.written.append(body)
                lab.content, lab.etag = body, '"new"'
                lab.calls.append(("PUT", 503))
                self.reply(503, b"")

    def collect():
        with setup.project_source() as (config, _):
            result = run_once(config, _FakeClient(visible_pr=True, include_commit=True,
                                                  include_review_comment=bool(lab.previews) and lab.different),
                              cas_root=setup.state/"cas", preview_root=setup.state/"preview", now=DAY)
        assert result["date_jst"] == seed["date_jst"] == JST_YESTERDAY
        lab.previews.append(result)
        return result

    def publish(preview):
        result = publish_verified_daily(preview, cas_root=setup.state/"cas", shared=shared)
        lab.outputs.append(result)
        return result

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        def loopback(parsed, *, timeout):
            assert parsed.scheme == "https" and parsed.netloc == "cloud.invalid" and parsed.path == path
            return http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)
        monkeypatch.setattr(wire, "_connection", loopback)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        lab.state, lab.cas = tmp_path/"job", setup.state/"cas"
        lab.open = lambda: DailyJob(lab.state, collect, configured=lambda: True, publisher=publish)
        try:
            yield lab
        finally:
            lab.release.set()
            server.shutdown()
            thread.join(3)


@contextmanager
def home(job):
    # Fresh snapshot_app assigns daily_job after make_server; the status
    # reader must resolve that attached instance, not construct another one.
    with console(publication_observer=lambda: None) as app:
        app.daily_job = job
        yield app


def submit(app, request_id, *, expected="accepted"):
    code, _, body = response(app, path="/api/v1/operation-session")
    assert code == 200
    origin = f"http://127.0.0.1:{app.server_port}"
    conn = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=5)
    try:
        conn.request("POST", "/api/v1/daily/runs", body=json.dumps({"request_id": request_id}),
                     headers={"Content-Type":"application/json", "Origin":origin,
                              "X-Obsidian-CSRF":json.loads(body)["csrf_token"]})
        reply = conn.getresponse()
        receipt = json.loads(reply.read())
        assert reply.status == 202 and receipt["outcome"] == expected
        return receipt["run_id"]
    finally:
        conn.close()


def wait(job):
    job._worker.join(6)
    assert not job._worker.is_alive()


def fresh_epoch(app):
    with app.status_singleflight._lock:
        app.status_singleflight._expires = 0


def history(app, lab):
    counts = len(lab.calls), len(lab.previews), len(lab.cas_reads)
    fresh_epoch(app)
    code, _, raw = response(app)
    assert code == 200
    pipeline = json.loads(raw)["github_pipeline"]
    assert pipeline["last_verified_pipeline_success"] is None
    assert pipeline["active_incident"] == pipeline["retrying"] == "unknown"
    assert counts == (len(lab.calls), len(lab.previews), len(lab.cas_reads))
    assert all(x.encode() not in raw for x in (EXPECTED_URL, A,B,C, "NC-SYNTHETIC", "Old daily progress.",
                                                *(p["capture_sha256"] for p in lab.previews),
                                                *(p["digest_sha256"] for p in lab.previews)))
    assert pipeline["daily_runs"]["coverage"] == "recent"
    return pipeline["daily_runs"]["runs"]


def exercise(job, app, lab, observe):
    aid = submit(app,A)
    wait(job)
    a = job.run(aid)
    assert a["status"] == "publish_failed" and a["failure_code"] == "outcome_unconfirmed"
    assert lab.calls == [("GET",200),("PUT",412)] and lab.content == EDITED and not lab.outputs
    (old,) = observe("A")
    assert old["run_id"] == aid and old["status"] == "publish_failed" and old["publication_outcome"] is None
    assert old["date_jst"] == JST_YESTERDAY

    lab.pause = True
    bid = submit(app,B)
    try:
        assert bid != aid and lab.arrived.wait(6)
        pending, still_failed = observe("running")
        assert still_failed == old
        assert pending["run_id"] == bid and pending["status"] == "running" and pending["date_jst"] is None
    finally:
        lab.release.set()
    wait(job)
    b = job.run(bid)
    assert b["status"] == "published" and b["publication_outcome"] == "recovered"
    assert b["request_id"] == B and a["request_id"] == A
    assert lab.calls == [("GET",200),("PUT",412),("GET",200),("PUT",503),("GET",200)]
    assert b["date_jst"] == a["date_jst"] == JST_YESTERDAY and len(lab.previews) == 2
    for row in (a,b):
        digest = read_standard_digest(lab.cas, row["capture_sha256"])
        assert (digest.date,digest.sha256) == (row["date_jst"],row["digest_sha256"])
    for key in ("capture_sha256","digest_sha256"):
        assert (a[key] != b[key]) == lab.different
    (out,) = lab.outputs
    assert (out["date_jst"],out["capture_sha256"],out["digest_sha256"]) == (
        b["date_jst"],b["capture_sha256"],b["digest_sha256"])
    (written,) = lab.written
    assert lab.content == written
    assert out["before_content_sha256"] == sha256(EDITED).hexdigest()
    assert out["after_content_sha256"] == sha256(written).hexdigest()
    prefix, heading, tail = EDITED.partition(b"# Project Progress\n")
    expected = (prefix+heading+(digest.render().rstrip("\n")+"\n\n").encode()
                +b"# Other\n"+tail.split(b"# Other\n")[1])
    assert written == expected  # whole Daily matches B's CAS-derived section plus untouched bytes
    verified, failed = observe("B")
    assert (verified["run_id"],verified["status"],verified["publication_outcome"]) == (bid,"published","recovered")
    assert failed == old and verified["date_jst"] == old["date_jst"] and job.run(aid) == a
    return a,b


@pytest.mark.parametrize("different", [False, True], ids=["identical_cas","different_cas"])
def test_same_day_failure_is_not_recovered_by_another_request(b4, different):
    b4.different = different
    with b4.open() as job, home(job) as app:
        a,b = exercise(job, app, b4, lambda _: history(app,b4))
        cid = submit(app,C)
        wait(job)
        saved = history(app,b4)
        assert [row["run_id"] for row in saved] == [cid,b["run_id"],a["run_id"]]
        assert [row["publication_outcome"] for row in saved] == ["already_desired","recovered",None]
        assert len(b4.calls) == 6 and b4.calls[-1] == ("GET",200)
    # Make the remote differ from ANY successful result. Reopening and
    # replaying a request must return its own durable record, not re-check it.
    b4.content = b"# External edit after all three runs\n"
    before = list(b4.calls)
    reads = len(b4.cas_reads)
    assert {stage for stage,_ in b4.cas_reads} == {"capture","evidence","receipt"}
    cas_bytes = {p:p.read_bytes() for p in b4.cas.glob("*/*")}
    assert all(cas_bytes.values())
    with b4.open() as restarted, home(restarted) as app:
        assert submit(app,A,expected="replayed") == a["run_id"]
        assert submit(app,B,expected="replayed") == b["run_id"]
        assert history(app,b4) == saved
        assert restarted.run(a["run_id"]) == a and restarted.run(b["run_id"]) == b
    assert b4.calls == before and len(b4.previews) == 3 and len(b4.written) == 1 and len(b4.cas_reads) == reads
    assert {p:p.read_bytes() for p in b4.cas.glob("*/*")} == cas_bytes
    print(json.dumps({"same_jst":a["date_jst"],"same_capture_and_digest": not different,
                      "A":a["status"],"B":b["publication_outcome"],"C":saved[0]["publication_outcome"],
                      "wire":before,"restart_replay_extra_dav":len(b4.calls)-len(before),
                      "restart_replay_extra_cas_reads":len(b4.cas_reads)-reads}))


@pytest.mark.skipif(not os.environ.get("OA316_CHROMIUM"), reason="set OA316_CHROMIUM for the real served home")
def test_served_home_displays_both_b4_runs_not_a_day_level_recovery(b4):
    from playwright.sync_api import expect, sync_playwright
    with b4.open() as job, home(job) as app, sync_playwright() as pw:
        # Distinguish contention from schema rejection if a rendered snapshot is missing.
        reads = []
        read_rows = job.recent_history_rows
        def traced_read():
            rows = read_rows()
            reads.append("busy" if rows is None else len(rows))
            return rows
        job.recent_history_rows = traced_read
        origin = f"http://127.0.0.1:{app.server_port}"
        chrome = shutil.which(os.environ["OA316_CHROMIUM"])
        assert chrome
        browser = pw.chromium.launch(executable_path=chrome, chromium_sandbox=True)
        with browser.new_context(service_workers="block") as ctx:
            paths = []
            def gate(route):
                u = urlsplit(route.request.url)
                assert u.scheme == "http" and u.netloc == urlsplit(origin).netloc and route.request.method == "GET"
                paths.append(u.path)
                route.continue_()
            ctx.route("**/*",gate)
            page = ctx.new_page()
            url = origin+"/api/v1/status"
            with page.expect_response(url):
                page.goto(origin+"/",wait_until="commit")
            listing = page.locator("#github-daily-history-list")
            expect(listing).to_contain_text("記録なし")
            def observe(phase):
                counts = len(b4.calls), len(b4.previews), len(b4.cas_reads)
                fresh_epoch(app)
                with page.expect_response(url) as got:
                    page.locator("#manager-refresh").click()
                rows = got.value.json()["github_pipeline"]["daily_runs"]["runs"]
                assert rows is not None, (phase, reads)
                items = listing.locator("li")
                expect(items).to_have_count(len(rows))
                for i, row in enumerate(rows):
                    expect(items.nth(i)).to_contain_text(row["run_id"])
                    if row["status"] == "publish_failed":
                        expect(items.nth(i)).to_contain_text("反映失敗・結果未確認")
                        expect(items.nth(i)).not_to_contain_text("読戻しで一致")
                    elif row["status"] == "running":
                        expect(items.nth(i)).to_contain_text("実行中")
                    else:
                        expect(items.nth(i)).to_contain_text("この実行のPUT応答は未確定、その後の読戻しで一致")
                assert counts == (len(b4.calls),len(b4.previews),len(b4.cas_reads))
                return rows
            a,b = exercise(job, app, b4, observe)
            assert paths.count("/api/v1/status") == 4
            # Drop only the attached B4 job. A successful status response must
            # erase old B4 rows without hiding independent Compactor evidence.
            app.daily_job = None
            fresh_epoch(app)
            with page.expect_response(url):
                page.locator("#manager-refresh").click()
            expect(listing).to_have_text("未確認")
            expect(page.locator("#github-publication-systemd")).to_contain_text("直近成功")
            assert paths.count("/api/v1/status") == 5 and len(b4.calls) == 5
            print(json.dumps({"chromium":browser.version,"A":a["status"],"B":b["publication_outcome"],
                              "status_gets":paths.count("/api/v1/status"),"detached":listing.inner_text(),
                              "wire":b4.calls},ensure_ascii=False))
        browser.close()
