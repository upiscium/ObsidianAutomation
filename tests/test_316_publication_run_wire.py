"""Real publisher, one-ref Git send/receive, independent ref read and read-only Dashboard.

The private runner IDs are synthetic. The dedicated SSH stand-in launches
git-receive-pack on ONE disposable bare repo, never ssh or a network socket.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from textwrap import dedent
from urllib.parse import urlsplit

import pytest

from obsidian_automation import github_publication_check as check
from obsidian_automation import github_publication_status_file as store
from obsidian_automation.public_publish import PROJECTION_COMMIT_SUBJECT, publish_projection
from test_316_publication_chain import console, observations, publication
from test_316_publisher_workflow import START, WORKFLOW
from test_local_publication_preview import fixture, git

RUNS = {"A": "84061001", "B":"84061002", "C":"84061003"}
SSH_TARGET = "git@github.com:upiscium/ObsidianCore.git"


@pytest.fixture
def twins(publication, fixture, tmp_path, monkeypatch):
    pub = publication
    env = {"PATH":os.environ["PATH"], "HOME":str(tmp_path), "LC_ALL":"C",
           "GIT_CONFIG_NOSYSTEM":"1", "GIT_CONFIG_GLOBAL":os.devnull, "GIT_TERMINAL_PROMPT":"0"}
    checkouts = {"A":pub.core}
    for role in ("B","C"):
        checkout = tmp_path / ("checkout-"+role)
        git(tmp_path,"clone","--quiet",pub.remote.as_uri(),str(checkout))
        checkouts[role] = checkout
    for name in ("GIT_AUTHOR_DATE","GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name,"2026-01-12T00:00:00Z")
    before, tip = pub.prepare()
    for role,checkout in checkouts.items():
        if role != "A":
            built = publish_projection(source=fixture["source"],destination=checkout,config_path=pub.policy,
                                       commit_message=PROJECTION_COMMIT_SUBJECT,author_name="Fixture",
                                       author_email="fixture@example.invalid")
            assert built.commit_sha == tip
        git(checkout,"remote","set-url","origin",SSH_TARGET)
    assert before != tip and git(pub.remote,"rev-parse","main")==before
    sends, advances = tmp_path/"receivers", tmp_path/"accepted-updates"
    shim = tmp_path/"fixture-send"
    shim.write_text("#!/bin/sh\nset -eu\n" +
        """test "$#" = 2 && test "$1" = git@github.com && test "$2" = "git-receive-pack 'upiscium/ObsidianCore.git'" || exit 95\n""" +
        f"printf 'session\\n' >>{shlex.quote(str(sends))}\nexec git-receive-pack {shlex.quote(str(pub.remote))}\n")
    shim.chmod(0o700)
    post = pub.remote/"hooks/post-receive"
    post.write_text("#!/bin/sh\ncat >>"+shlex.quote(str(advances))+"\n")
    post.chmod(0o700)
    suffix = dedent(START + WORKFLOW.read_text().split(START)[1])
    saved = {}

    def send(role):
        work = tmp_path / ("run-"+role)
        work.mkdir(mode=0o700)
        # Capture ONLY the clean observer invocation. Process it with the real
        # CLI below, optionally delayed; no hand-constructed Git acknowledgement.
        probe = work/"python3"
        probe.write_text(f"#!{sys.executable} -I\nimport sys,os,json\nfrom pathlib import Path\n"
                         f"dest=Path({str(work)!r})\n(dest/'stdin').write_bytes(sys.stdin.buffer.read())\n"
                         "(dest/'call').write_text(json.dumps([sys.argv[1:],dict(os.environ)]))\n")
        probe.chmod(0o700)
        automation=work/"automation"
        (automation/"configs").mkdir(parents=True)
        (automation/"configs/public-export.example.toml").write_bytes(pub.policy.read_bytes())
        options={**env,"PATH":str(work)+":"+env["PATH"],"work_dir":str(work),"before":before,
                 "automation_dir":str(automation),"core_dir":str(checkouts[role]),
                 "RECORD_PUBLIC_REF":"true","GITHUB_REPOSITORY_ID":"31642","GITHUB_RUN_ID":RUNS[role],
                 "GITHUB_RUN_ATTEMPT":"1","GIT_ALLOW_PROTOCOL":"ssh","GIT_SSH_VARIANT":"simple",
                 "GIT_SSH_COMMAND":shlex.quote(str(shim))}
        p=subprocess.run(["bash","-euo","pipefail","-c",suffix],env=options,cwd=work,
                         stdin=subprocess.DEVNULL,capture_output=True,timeout=12)
        assert (p.returncode != 0 if role=="A" else p.returncode==0), (p.returncode,p.stderr)
        argv,clean=json.loads((work/"call").read_bytes())
        assert argv[:3]==["-P","-m","obsidian_automation.github_publication_check"]
        # The probe sees the environment after interpreter startup; Nix's
        # Python adds PYTHONNOUSERSITE=true even when invoked via env -i.
        assert set(clean) <= {"PATH","PYTHONPATH","GITHUB_REPOSITORY_ID","GITHUB_RUN_ID","GITHUB_RUN_ATTEMPT",
                              "LC_CTYPE","PYTHONNOUSERSITE"}
        assert clean.get("PYTHONNOUSERSITE","true") in ("true","1")
        assert clean["GITHUB_RUN_ID"]==RUNS[role]
        report=(work/"stdin").read_bytes()
        saved[role]=(argv[3:],clean,report)
        return p.returncode

    def observe(role, report_of=None):
        argv,clean,own=saved[role]
        argv=list(argv)
        if report_of:
            # Deliberately substitute B's complete *successful* report at
            # A's read, even with the same candidate and a claimed zero exit.
            argv[argv.index("--dispatch")+1]="push_returned"
        report=saved[report_of][2] if report_of else own
        n=len(pub.trace)
        with monkeypatch.context() as mp:
            for k in ("GITHUB_REPOSITORY_ID","GITHUB_RUN_ID","GITHUB_RUN_ATTEMPT"):
                mp.setenv(k,clean[k])
            mp.setattr(sys,"stdin",io.TextIOWrapper(io.BytesIO(report)))
            rc=check.main(argv)
        reads=[op for op in pub.trace[n:] if op in ("clone","ls-remote")]
        assert rc in (0,1) and reads==(["clone","ls-remote"] if rc==0 else ["clone"])
        return reads

    def scenario():
        hook=pub.remote/"hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n"); hook.chmod(0o700)
        assert send("A")!=0 and git(pub.remote,"rev-parse","main")==before and not advances.exists()
        yield "A_rejected",observe("A")
        hook.rename(hook.with_name("held-refusal"))
        assert send("B")==0 and git(pub.remote,"rev-parse","main")==tip
        yield "B_advanced",observe("B")
        yield "A_delayed",observe("A")
        yield "A_given_B_report",observe("A","B")
        assert send("C")==0  # a process exit of 0, but porcelain says already up to date
        yield "C_noop_send",observe("C")
        assert sends.read_text().splitlines()==["session"]*3
        assert advances.read_text().splitlines()==[f"{before} {tip} refs/heads/main"]

    def private_bytes():
        return [str(pub.area),str(tmp_path),before,tip,*RUNS.values(),SSH_TARGET,"OA316-DISPATCH",
                *(e.run_key for e in (store.read_publication_history().latest,
                                      store.read_publication_history().last_advanced) if e and e.run_key)]

    def snapshot():
        st=(pub.area/store._LEAF).stat()
        return (list(pub.trace), (pub.area/store._LEAF).read_bytes(), st.st_ino, st.st_mtime_ns,
                sends.read_bytes(), advances.read_bytes() if advances.exists() else b"")
    return scenario, private_bytes, snapshot


EXPECTED = {
    "A_rejected":("ref_mismatch","unconfirmed",None), "B_advanced":("matched","verified_advance",True),
    "A_delayed":("matched_after_error","unconfirmed",False), "A_given_B_report":("matched","unconfirmed",False),
    "C_noop_send":("matched","already_present",False),
}


def test_competing_publisher_attempts_do_not_inherit_a_ref_match(twins):
    scenario, private, snapshot=twins
    rows=[]
    proof_time=None
    for label,reads in scenario():
        untouched=snapshot()
        # New Dashboard instances reread the fixed history; no access to send receipts or a Git remote.
        with console() as server:
            pipeline,raw=observations(server)
            assert observations(server)[0]==pipeline
        assert snapshot()==untouched and not any(v.encode() in raw for v in private())
        v=pipeline["public_projection"]
        proof=v["last_verified_success"]
        summary=(v["last_ref_check"]["outcome"],v["latest_run_effect"],proof["same_as_latest"] if proof else None)
        assert summary==EXPECTED[label]
        if label=="A_rejected":
            assert proof is v["last_verified_ref_match"] is None
        elif label=="B_advanced":
            proof_time=proof["observed_at"]
            assert proof_time==v["last_ref_check"]["observed_at"]
        else:
            assert proof["observed_at"]==proof_time < v["last_ref_check"]["observed_at"]
            assert v["last_verified_ref_match"]==v["last_ref_check"]
        rows.append(dict(case=label,public_read=summary[0],run_effect=summary[1],same_as_latest=summary[2],
                         historical_verified_time=proof["observed_at"] if proof else None,reads=reads,
                         dashboard_git=0,pipeline_success=pipeline["last_verified_pipeline_success"]))
    print("RUN_REF_TRACE",json.dumps(dict(identical_candidate=True,dispatches=3,accepted_ref_updates=1,
                                          dashboard_ref_updates=0,observations=rows),sort_keys=True))


@pytest.mark.skipif(not os.environ.get("OA316_CHROMIUM"), reason="requires opt-in sandboxed browser")
def test_served_browser_shows_ref_match_not_another_runs_update(twins):
    from playwright.sync_api import sync_playwright, expect
    scenario,private,snapshot=twins
    with console() as server, sync_playwright() as pw:
        origin=f"http://127.0.0.1:{server.server_port}"
        browser=pw.chromium.launch(executable_path=shutil.which(os.environ["OA316_CHROMIUM"]),chromium_sandbox=True)
        with browser.new_context(service_workers="block") as ctx:
            requests=[]
            def guarded(route):
                u=urlsplit(route.request.url)
                assert f"{u.scheme}://{u.netloc}"==origin and route.request.method=="GET"
                requests.append(u.path)
                route.continue_()
            ctx.route("**/*",guarded)
            page=ctx.new_page()
            def act(label, action):
                with server.status_singleflight._lock: server.status_singleflight._expires=0
                with page.expect_response(origin+"/api/v1/status") as resp:
                    if action=="open":page.goto(origin+"/",wait_until="commit")
                    elif action=="reload":page.reload(wait_until="commit")
                    else:page.locator("#manager-refresh").click()
                assert resp.value.status==200
                row=page.locator("#github-publication-run")
                proof=page.locator("#github-publication-run-verified")
                text={"verified_advance":"この実行で更新を検証","unconfirmed":"この実行の更新は未確認",
                      "already_present":"既に一致・この送信による更新なし"}[EXPECTED[label][1]]
                expect(row).to_contain_text(text)
                expect(proof).to_contain_text("未確認" if label=="A_rejected" else "同じ実行" if label=="B_advanced" else "別の実行")
                expect(page.locator("#github-publication-systemd")).to_contain_text("直近成功")
                if label=="A_delayed":
                    expect(page.locator("#github-publication-latest")).to_contain_text("push エラー後の読戻しで一致")
                assert not any(s in row.inner_text()+proof.inner_text() for s in private())
                return [row.inner_text(),proof.inner_text()]
            rows={}
            for i,(label,_) in enumerate(scenario()):
                untouched=snapshot()
                rows[label]=act(label,"open" if i==0 else "refresh")
                if label=="A_delayed": assert act(label,"reload")==rows[label]
                assert snapshot()==untouched
            assert requests.count("/api/v1/status")==6
            print("RUN_DOM_TRACE",json.dumps(dict(rows=rows,status_gets=6,extra_git=0,chromium=browser.version),
                                             ensure_ascii=False,sort_keys=True))
        browser.close()
