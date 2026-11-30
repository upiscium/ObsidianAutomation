"""#316: guarded publisher → disposable public main → fixed receipt → actual Status.

The Git transport target is mapped to a local *bare* repository in the test
only. No production Dashboard, runner account, systemd or credentials.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
import shutil
import subprocess
import threading
from urllib.parse import urlsplit

import pytest

from obsidian_automation import admin_dashboard, github_publication_check as check
from obsidian_automation import github_publication_status_file as store
from obsidian_automation import local_publication_preview as preview
from obsidian_automation.admin_status import aggregate_status
from obsidian_automation.github_b3_attempts import B3AttemptJournal
from obsidian_automation.github_publication_status import project_publication
from obsidian_automation.public_publish import publish_projection, PROJECTION_COMMIT_SUBJECT
from obsidian_automation.webui_b3_journal_read import B3JournalReadAdapter
from test_admin_dashboard import response
from test_admin_status import timer, service
from test_github_b3_job import setup_job, _invoke
from test_local_publication_preview import fixture, git


def successful_unit():
    def runner(argv, **_):
        assert argv[:2] == ["systemctl", "show"]
        assert argv[2] in ("obsidian-github-compactor.service", "obsidian-github-sync.timer")
        fields = timer() if argv[2].endswith(".timer") else service()
        return subprocess.CompletedProcess(argv, 0, "\n".join(f"{k}={v}" for k,v in fields.items())+"\n", "")
    return aggregate_status(runner=runner, service_ids=("github-sync",))


@pytest.fixture
def publication(fixture, tmp_path, monkeypatch):
    core, remote = fixture["core"], fixture["core_remote"]
    policy = fixture["config"].policy_path
    folder = tmp_path / "status-area"
    folder.mkdir(mode=0o700)
    if os.geteuid() == 0:
        pytest.skip("requires nonroot publisher and Dashboard; root is not an authorized producer")
    # The service UID/directory are the only OS attestation substitutions.
    monkeypatch.setattr(store, "_uid", os.geteuid)
    monkeypatch.setattr(store, "_open_directory", lambda _: os.open(folder, os.O_RDONLY | os.O_DIRECTORY))
    native_git = preview._git
    trace, pushes = [], []
    access = {"offline":False}

    def local_git(args, *, env, cwd, **opts):
        # Assert the fixed repo, branch and lack of auth in readback operations.
        if args[0] in ("ls-remote", "clone"):
            assert args.count(check.PUBLIC_CORE) == 1
            assert not ({"SSH_AUTH_SOCK","GIT_SSH_COMMAND","GITHUB_TOKEN","CORE_DEPLOY_KEY"} & set(env))
            assert env["GIT_ALLOW_PROTOCOL"] == "https" and env["GIT_CONFIG_VALUE_0"] == "false"
            assert ("refs/heads/main" in args if args[0]=="ls-remote" else "--bare" in args and "main" in args)
            url = (tmp_path/"not-present.git" if access["offline"] else remote).as_uri()
            args = [url if a == check.PUBLIC_CORE else a for a in args]
        assert args[0] in {"ls-remote","clone","rev-parse","rev-list","status","log","diff"}
        trace.append(args[0])
        return native_git(args, cwd=cwd, env={**env, "GIT_ALLOW_PROTOCOL":"file"}, **opts)
    monkeypatch.setattr(preview, "_git", local_git)

    class Publisher:
        def prepare(self):
            before = git(core,"rev-parse","HEAD")
            result = publish_projection(source=fixture["source"],destination=core,config_path=policy,
                                        commit_message=PROJECTION_COMMIT_SUBJECT,author_name="Fixture",
                                        author_email="fixture@example.invalid")
            return before, result.commit_sha or before

        def push(self):
            pushes.append(git(core, "push","origin","HEAD:main"))

        def observe(self, pair, dispatch):
            before, head = pair
            rc = check.main(["--checkout", str(core), "--policy", str(policy), "--before", before,
                             "--candidate", head, "--dispatch", dispatch])
            assert rc != 2
            return store.read_publication_history()

        def update_source(self):
            (fixture["source"]/"98-System/view.js").write_text("another projected change\n")

    api = Publisher()
    api.trace, api.pushes, api.area, api.access = trace, pushes, folder, access
    api.core, api.remote, api.policy = core, remote, policy
    return api


@contextmanager
def console(*, port=None, observer=successful_unit, ai_observer=None, request_history_observer=lambda: None,
            publication_observer=store.read_publication_history):
    ports = {"b3":port} if port else None
    if ai_observer is None:
        ai_observer = lambda: {"freshness": "unavailable", "health": "unknown"}
    with admin_dashboard.make_server(port=0, observer=observer, ai_observer=ai_observer,
                                     publication_observer=publication_observer,
                                     request_history_observer=request_history_observer,
                                     workflow_control_read_ports=ports) as app:
        thread = threading.Thread(target=app.serve_forever,kwargs={"poll_interval":.01})
        thread.start()
        try:
            yield app
        finally:
            app.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def observations(app):
    code, _, raw = response(app)
    assert code == 200
    v = json.loads(raw)
    assert v["services"][0]["latest_execution"] == "succeeded" and v["services"][0]["health"] == "observed_success"
    assert v["authority"] == "observation_only" and not any(v["actions"].values())
    pipeline = v["github_pipeline"]
    assert pipeline["last_verified_pipeline_success"] is pipeline["last_attempt"] is None
    assert pipeline["active_incident"] == pipeline["retrying"] == "unknown"
    return v["github_pipeline"], raw


def test_process_success_staged_push_ack_and_actual_readback_are_distinct(publication, setup_job):
    pub = publication
    pair = pub.prepare()
    assert pair[0] != pair[1] and git(pub.remote,"rev-parse","main") == pair[0]
    # B3 producer performs its own two matching Vault GETs. This is not a push to GitHub.
    with B3AttemptJournal(setup_job["root"], initialize=True) as journal:
        assert _invoke(journal,setup_job)["writer_readback"] == "two_fresh_gets_match_receipt_hashes"
        before_dav = list(setup_job["transport"].calls)
        port = B3JournalReadAdapter(journal)
        with console(port=port) as app:
            pipeline, _ = observations(app)
        assert pipeline["project_sync"]["last_pair_completed_at"] and not pub.trace and not pub.pushes
        assert pipeline["public_projection"]["last_verified_success"] is None
        # The fixture really pushes once, but a successful send alone must not mint proof.
        pub.push()
        assert git(pub.remote,"rev-parse","main") == pair[1]
        pub.access["offline"] = True
        unverified = pub.observe(pair,"push_returned")
        n = len(pub.trace)
        with console(port=port) as app:
            pipeline, _ = observations(app)
        assert pipeline["public_projection"]["last_ref_check"]["outcome"] == "unavailable"
        assert unverified.last_verified is pipeline["public_projection"]["last_verified_success"] is None
        assert len(pub.trace) == n
        # No retry. Independent bare fetch of main + parent/tree + final ls-remote before attesting.
        pub.access["offline"] = False
        confirmed = pub.observe(pair,"push_returned")
        after = pub.trace[n:]
        assert after.count("clone") == after.count("ls-remote") == 1 and after[-1]=="ls-remote"
        assert confirmed.latest == confirmed.last_verified and confirmed.latest.outcome == "matched"
        n = len(pub.trace)
        with console(port=port) as app:
            pipeline, raw = observations(app)
        assert pipeline["public_projection"]["last_verified_ref_match"]["observed_at"] == \
            confirmed.latest.observed_at.isoformat(timespec="microseconds").replace("+00:00","Z")
        assert pipeline["public_projection"]["last_verified_success"] is None  # v1-style unbound reader
        assert pipeline["project_sync"]["last_pair_completed_at"]
        assert all(s.encode() not in raw for s in (*pair, "example.invalid", str(pub.area), "98-System",
                                                    "private-test-secret", "fixture-generation"))
        assert len(pub.trace)==n and setup_job["transport"].calls==before_dav and len(pub.pushes)==1
        print(json.dumps({"systemd":"succeeded", "inbound_vault_pair":"verified", "after_push_without_readback":
                          unverified.last_verified, "public_ref_check":confirmed.latest.outcome, "fixture_pushes":len(pub.pushes),
                          "independent_fetches":after.count("clone"), "final_ref_reads":after.count("ls-remote"),
                          "dashboard_extra_git":len(pub.trace)-n, "dashboard_extra_dav":len(setup_job["transport"].calls)-len(before_dav),
                          "pipeline_success":pipeline["last_verified_pipeline_success"]}))


def test_historical_success_is_not_noop_newer_mismatch_or_current_health(publication):
    pub = publication
    pair = pub.prepare(); pub.push()
    first = pub.observe(pair,"push_error")  # lost acknowledgement, not evidence until independently compared
    assert first.latest.outcome == "matched_after_error"
    noop = pub.prepare()
    assert noop == (pair[1], pair[1])
    second = pub.observe(noop,"not_sent")
    assert second.latest.outcome == "no_change" and second.last_verified == first.latest
    pub.update_source()
    different = pub.prepare()  # deliberately keep remote at the earlier SHA
    third = pub.observe(different,"push_error")
    assert third.latest.outcome == "ref_mismatch" and third.last_verified == first.latest
    with console() as app:
        result, _ = observations(app)
    view = result["public_projection"]
    assert view["last_ref_check"]["outcome"]=="ref_mismatch" and view["last_verified_ref_match"]["outcome"]=="matched_after_error"
    assert view["last_verified_success"] is None and view["latest_run_effect"] is None
    assert view["last_ref_check"]["observed_at"] > view["last_verified_ref_match"]["observed_at"]
    stale = project_publication(third, now=datetime.now(timezone.utc)+timedelta(days=2))
    assert stale["last_verified_ref_match"]["freshness"] == stale["last_ref_check"]["freshness"] == "stale"
    assert len(pub.pushes)==1 and git(pub.remote,"rev-parse","main") == pair[1]


@pytest.mark.parametrize("bad", ["different_head","unmarked","dirty","unrelated_parent","wrong_mode","zero","out_of_scope"])
def test_no_matching_ref_evidence_for_unbound_candidate(publication,bad):
    pub = publication
    before,candidate = pub.prepare()
    dispatch = "push_returned"
    if bad == "wrong_mode": dispatch = "not_sent"
    if bad == "different_head": candidate = "e"*40
    if bad == "unrelated_parent": before = "a"*40
    if bad == "zero": before = "0"*40
    if bad in ("unmarked","out_of_scope"):
        before = candidate
        (pub.core/"README.md").write_text("private canary")
        git(pub.core,"add","README.md")
        message = ("unmarked" if bad=="unmarked" else "fixture\n\nObsidian-Projection: v1")
        git(pub.core,"commit","-m", message)
        candidate = git(pub.core,"rev-parse","HEAD")
    if bad == "dirty": (pub.core/"README.md").write_text("dirty")
    assert check.main(["--checkout",str(pub.core),"--policy",str(pub.policy),"--before",before,
                       "--candidate",candidate,"--dispatch",dispatch]) == 2
    assert "clone" not in pub.trace and "ls-remote" not in pub.trace and not list(pub.area.iterdir())


@pytest.mark.skipif(not os.environ.get("OA316_CHROMIUM"), reason="set OA316_CHROMIUM for the real private browser check")
def test_served_home_separates_systemd_from_publication_and_drops_stale_ui(publication, setup_job):
    from playwright.sync_api import expect, sync_playwright

    pub = publication
    pair = pub.prepare()
    pub.push()
    pub.access["offline"] = True
    assert pub.observe(pair, "push_returned").latest.outcome == "unavailable"
    before_home = len(pub.trace)
    broken = {"status": False, "ai": False}

    def observe_unit():
        if broken["status"]:
            raise OSError("synthetic observation failure")
        return successful_unit()

    def observe_ai():
        return {} if broken["ai"] else {"freshness": "unavailable", "health": "unknown"}

    with B3AttemptJournal(setup_job["root"], initialize=True) as journal, sync_playwright() as pw:
        assert _invoke(journal, setup_job)["writer_readback"] == "two_fresh_gets_match_receipt_hashes"
        dav_before = len(setup_job["transport"].calls)
        chrome = shutil.which(os.environ["OA316_CHROMIUM"])
        assert chrome, "OA316_CHROMIUM must identify an installed, sandbox-capable Chromium"
        browser = pw.chromium.launch(executable_path=chrome, chromium_sandbox=True)
        with console(port=B3JournalReadAdapter(journal), observer=observe_unit, ai_observer=observe_ai) as app:
            _check_home(browser, app, pub, pair, before_home, broken, setup_job["transport"], dav_before, expect)
        browser.close()


def _check_home(browser, app, pub, pair, before_home, broken, dav, dav_before, expect):
    origin = f"http://127.0.0.1:{app.server_port}"
    status_url = origin + "/api/v1/status"
    with browser.new_context(service_workers="block") as ctx:
        requests = []

        def gate(route):
            u = urlsplit(route.request.url)
            assert u.scheme == "http" and u.netloc == f"127.0.0.1:{app.server_port}"
            assert route.request.method == "GET"
            requests.append(u.path)
            route.continue_()

        def new_epoch():
            # Expire only the one-second test-server cache, never recollect here.
            with app.status_singleflight._lock:
                app.status_singleflight._expires = 0

        ctx.route("**/*", gate)
        page = ctx.new_page()
        systemd = page.locator("#github-publication-systemd")
        b3 = page.locator("#github-pair-verified")
        latest = page.locator("#github-publication-latest")
        proof = page.locator("#github-publication-verified")
        run = page.locator("#github-publication-run")
        refresh = page.locator("#manager-refresh")
        unknown = "GitHub 公開 main の最後の ref 一致: 未確認"

        with page.expect_response(status_url) as initial:
            page.goto(origin + "/", wait_until="commit")
        assert initial.value.status == 200
        expect(proof).to_be_visible()
        expect(systemd).to_contain_text("直近成功")
        expect(b3).to_contain_text("確認済みの処理の完了日時")
        expect(latest).to_contain_text("読戻し不能・反映未確認")
        expect(proof).to_have_text(unknown)
        expect(run).to_contain_text("この実行の更新は未確認")
        assert requests.count("/api/v1/status") == 1 and len(pub.trace) == before_home
        b3_before = b3.inner_text()

        pub.access["offline"] = False
        history = pub.observe(pair, "push_returned")  # observe only; no second push
        stamp = history.last_verified.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z")
        n = len(pub.trace)
        new_epoch()
        with page.expect_response(status_url) as verified:
            refresh.click()
        assert verified.value.status == 200
        expect(proof).to_contain_text("予定コミットと一致")
        expect(proof).to_contain_text(stamp + "（24時間以内）")
        expect(systemd).to_contain_text("直近成功")
        expect(b3).to_have_text(b3_before)
        assert requests.count("/api/v1/status") == 2
        verified_text = proof.inner_text()

        # A bad *AI* projection after a valid status GET used to erase a good GitHub result.
        # Reload the served page so renderAi runs; wait for the AI failure to be handled.
        broken["ai"] = True
        new_epoch()
        with page.expect_response(status_url) as bad_ai:
            page.reload(wait_until="commit")
        assert bad_ai.value.status == 200
        expect(page.locator("#pipeline-summary")).to_have_text("Pipeline: 現在の状態は未確認")
        expect(proof).to_have_text(verified_text)
        expect(b3).to_have_text(b3_before)
        assert requests.count("/api/v1/status") == 3

        broken["status"] = True
        new_epoch()
        with page.expect_response(status_url) as failed:
            refresh.click()
        # app.js does not consume an error body. Assert the real HTTP status and
        # rendered state here; test_admin_dashboard checks the redacted wire body.
        assert failed.value.status == 503
        expect(proof).to_have_text(unknown)
        expect(run).to_have_text("最後に照合した公開実行の更新: 未確認")
        expect(latest).to_have_text("GitHub 公開 main の直近の照合: 未確認")
        expect(systemd).to_contain_text("未確認")
        expect(b3).to_have_text("Project / Overview の Vault 読戻し: 未確認")
        assert requests.count("/api/v1/status") == 4
        assert len(pub.trace) == n and len(dav.calls) == dav_before and len(pub.pushes) == 1
        print(json.dumps({"chromium": browser.version, "verified_home": verified_text,
                          "after_http_503": proof.inner_text(), "status_gets": requests.count("/api/v1/status"),
                          "dashboard_extra_git": len(pub.trace)-n, "dashboard_extra_dav": len(dav.calls)-dav_before},
                         ensure_ascii=False))
