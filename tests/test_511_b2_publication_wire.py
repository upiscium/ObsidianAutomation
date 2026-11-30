"""B2 job -> authenticated repo/branch observation -> local Publisher -> isolated Git receiver.

No real Vault, Gitea, Core, credential or DNS lookup. Git uses only file transport.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import uuid

import pytest

from obsidian_automation import b2_publication as publisher
from obsidian_automation import local_publication_delivery as delivery
from obsidian_automation import local_publication_preview as preview
from obsidian_automation import snapshot_adapter, snapshot_app
from obsidian_automation.b2_publication_origin import OriginUnavailable, read_origin
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from test_local_publication_delivery import fixture, git
from test_snapshot_setup import sample

SOURCE = "https://gitea.invalid/private/upiscium/ObsidianVault.git"
CORE = "https://github.com/upiscium/ObsidianCore.git"
ENDPOINT = sha256(SOURCE.encode()).hexdigest()
REPOSITORY = 511


@contextmanager
def origin_api(tmp, monkeypatch, repo):
    key, cert = tmp/"fixture.key", tmp/"fixture.pem"
    subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1",
                    "-subj","/CN=gitea.invalid","-addext","subjectAltName=DNS:gitea.invalid",
                    "-keyout",str(key),"-out",str(cert)],check=True,capture_output=True,timeout=10)
    monkeypatch.setenv("SSL_CERT_FILE",str(cert))
    token = secrets.token_urlsafe(32)
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get("Authorization") != "token "+token:
                self.send_error(403)
                return
            api = "/private/api/v1/repos/upiscium/ObsidianVault"
            if self.path == api:
                paths.append("repo")
                obj = {"id":REPOSITORY, "full_name":"upiscium/ObsidianVault", "private":True,
                       "clone_url":SOURCE, "default_branch":"main"}
            elif self.path == api+"/branches/main":
                paths.append("main")
                obj = {"name":"main", "commit":{"id":git(repo,"rev-parse","refs/heads/main")}}
            else:
                self.send_error(404)
                return
            data=json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1",0),Handler) as httpd:
        tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert,key)
        httpd.socket=tls.wrap_socket(httpd.socket,server_side=True)
        thread=threading.Thread(target=httpd.serve_forever,kwargs={"poll_interval":0.02})
        thread.start()
        resolve=socket.getaddrinfo

        def local(host,port,*args,**kw):
            assert host=="gitea.invalid" and int(port)==443
            return resolve("127.0.0.1",httpd.server_port,*args,**kw)

        monkeypatch.setattr(socket,"getaddrinfo",local)
        try:
            yield token,paths
        finally:
            httpd.shutdown()
            thread.join(2)
            assert not thread.is_alive()


def fixture_git(env, routes):
    env=dict(env, GIT_ALLOW_PROTOCOL="file")
    for name,local in routes.items():
        i=int(env["GIT_CONFIG_COUNT"])
        env.update({f"GIT_CONFIG_KEY_{i}":"url."+local+".insteadOf",
                    f"GIT_CONFIG_VALUE_{i}":name,"GIT_CONFIG_COUNT":str(i+1)})
    return env


@pytest.fixture
def connected(fixture, tmp_path, monkeypatch):
    cfg=fixture["config"]
    src,core=fixture["source_git"],fixture["core_git"]
    helpers=tmp_path/"bin"
    helpers.mkdir()
    stub=helpers/"rclone"
    stub.write_text(f"#!{sys.executable}\n"+'''import os,sys
from pathlib import Path
act,remote,mirror=sys.argv[3:6]
assert remote=="nextcloud:Vault"
target=Path(mirror)/"98-System/view.js"
if act=="sync":
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"verified synthetic bytes\\n")
elif act=="check":
    assert target.read_bytes()==b"verified synthetic bytes\\n"
else: sys.exit(2)
''')
    stub.chmod(0o700)
    monkeypatch.setenv("PATH",str(helpers)+os.pathsep+os.environ["PATH"])
    routes={SOURCE:src.as_uri(),CORE:core.as_uri()}
    git_env=snapshot_adapter.git_environment
    monkeypatch.setattr(snapshot_adapter,"git_environment",lambda *args,**kw: fixture_git(git_env(*args,**kw),routes))
    p1_env=preview._git_env
    monkeypatch.setattr(preview,"_git_env",lambda *args,**kw: fixture_git(p1_env(*args,**kw),routes))
    # Record receiver-side accepted ref transitions independently of publisher claims.
    updates=tmp_path/"accepted"
    hook=core/"hooks/post-receive"
    hook.write_text("#!/bin/sh\ncat >> "+shlex.quote(str(updates))+"\n")
    hook.chmod(0o700)
    ops=[]
    runner=preview._git

    def trace(args,**kw):
        ops.append(args[0])
        return runner(args,**kw)

    monkeypatch.setattr(preview,"_git",trace)
    with origin_api(tmp_path,monkeypatch,src) as (token,paths):
        store=SetupStore(cfg.b2_state,obscure=lambda _:"fixture")
        assert store.save(dict(sample(),git_token=token,git_url=SOURCE),probed=True)
        generation=store.generation()
        cfg.preview.state_dir.mkdir(mode=0o700)
        run=snapshot_app.make_snapshot_runner(store,None,repository_id=REPOSITORY,endpoint_sha256=ENDPOINT,settle_seconds=0)
        job=SnapshotJob(store.state,run,connection_generation=generation,origin_sink=snapshot_app.make_origin_sink(
            store.state,cfg.preview.state_dir,REPOSITORY,ENDPOINT))
        def submit():
            req=uuid.uuid4().hex
            submitted,row=job.submit(req)
            job._worker.join(10)
            assert submitted=="accepted" and not job._worker.is_alive() and row["run_id"]!=req
            record=job.run(row["run_id"])
            assert record["stage"]=="verify" and record["status"] in ("saved","no_changes")
            return record
        try:
            yield (submit,cfg,replace(cfg, b2_connection_generation=generation,
                                      origin_repo_id=REPOSITORY,origin_endpoint_sha256=ENDPOINT),
                   core,updates,paths,ops,token)
        finally:
            job.close()


def test_two_real_b2_runs_same_plan_only_second_updates(connected, tmp_path, capsys):
    submit,base,bound,core,updates,paths,ops,token=connected
    state, b2=base.preview.state_dir,base.b2_state
    def pins(run):
        return dict(run_id=run,repository_id=REPOSITORY,endpoint_sha256=ENDPOINT)
    def inspect(run):
        return publisher.publication_state(b2,state,**pins(run))
    def cli(action, run, extra=(), rc=0):
        assert publisher.main([action,"--b2-state",str(b2),"--publisher-state",str(state),"--run-id",run,
                               "--repository-id",str(REPOSITORY),"--endpoint-sha256",ENDPOINT,*extra])==rc
        return capsys.readouterr().out.strip()
    def plan(run):
        # Call the fixed local product intake (non-fixture URL policy). Only
        # here in the test does Git map the authenticated source/Core to files.
        pc=replace(base.preview,source_url=SOURCE,core_url=CORE,allow_file_fixture=False)
        return publisher.prepare_b2_preview(b2,pc,run_id=run,repository_id=REPOSITORY)
    def send(run): return delivery.deliver_disposable_fixture(replace(bound,b2_run_id=run))
    def files(run):
        return [(state/"b2-handoffs"/run/"source.json"),(state/"b2-handoffs"/run/"candidate.json"),
                (state/"deliveries"/run/"intent.json"),(state/"deliveries"/run/"result.json")]

    a=submit()
    aid=a["run_id"]
    assert a["status"]=="saved"
    assert cli("check-origin",aid)=="b2_publication=source_verified"
    assert inspect(aid)=="source_received" and not ops and not updates.exists()
    with pytest.raises(delivery.DeliveryError,match="producer_origin_pins_required"):
        delivery.deliver_disposable_fixture(replace(bound,b2_run_id=aid,origin_repo_id=None,origin_endpoint_sha256=None))
    assert not ops and not updates.exists()
    pa=plan(aid)
    core_before=git(core,"rev-parse","main")
    assert pa.origin.run_id==aid and pa.core_before_sha==core_before and pa.candidate_sha
    assert inspect(aid)=="candidate_bound" and ops.count("push")==0
    hook=core/"hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    first=send(aid)
    assert first.status=="unknown" and not first.attributed_update and not updates.exists()
    assert git(core,"rev-parse","main")==core_before and inspect(aid)=="unconfirmed"
    hook.rename(tmp_path/"held-synthetic-rejection")
    earlier={p:p.read_bytes() for p in files(aid)}

    b=submit()
    bid=b["run_id"]
    assert aid!=bid and a["remote_ref"]==b["remote_ref"] and b["status"]=="no_changes"
    # B2's no-change run did NOT send. Manually requesting the local
    # Publisher for B in this test is separate from any scheduler or webhook.
    assert ops.count("push")==1 and not updates.exists()
    assert inspect(bid)=="source_received"
    assert cli("check-origin",aid,rc=2)=="b2_publication=unconfirmed"
    assert read_origin(b2,**pins(aid),current=False)==pa.origin
    with pytest.raises(OriginUnavailable): plan(aid)
    pb=plan(bid)
    assert pb.origin.run_id==bid and pb.run_key==pa.run_key and pb.candidate_sha==pa.candidate_sha
    assert len(list((state/"receipts").iterdir()))==1
    plan_args=["--core-before-sha",pb.core_before_sha,"--policy-sha256",pb.policy_sha256,
               "--publisher-revision",pb.publisher_revision]
    assert cli("bind-plan",bid,plan_args)=="b2_publication=candidate_bound"
    second=send(bid)
    assert second.status=="published_verified" and second.attributed_update
    assert updates.read_text().splitlines()==[f"{core_before} {pb.candidate_sha} refs/heads/main"]
    assert git(core,"rev-parse","main")==pa.candidate_sha and ops.count("push")==2
    before_checks=ops.copy(),paths.copy()
    assert cli("inspect",bid)=="b2_publication=fixture_verified_update" and inspect(aid)=="unconfirmed"
    assert earlier=={p:p.read_bytes() for p in files(aid)}
    # A perfectly valid B result offered to A, identical target, SHA, P1 key
    # and generation. Keep A's real result; test in a separate diagnostic copy.
    sibling=tmp_path/"mismatched-state"
    shutil.copytree(state,sibling)
    (sibling/"deliveries"/aid/"result.json").write_bytes(files(bid)[-1].read_bytes())
    assert publisher.publication_state(b2,sibling,**pins(aid))=="unconfirmed"
    assert publisher.publication_state(b2,sibling,**pins(bid))=="fixture_verified_update"
    # A new interpreter is not given a publisher adapter, token, client,
    # Git configuration or an endpoint URL. Inspect persisted evidence only.
    for who, expected, rc in ((aid, "unconfirmed", 2), (bid, "fixture_verified_update", 0)):
        p=subprocess.run([sys.executable,"-B","-m","obsidian_automation.b2_publication","inspect",
                          "--b2-state",str(b2),"--publisher-state",str(state),"--run-id",who,
                          "--repository-id",str(REPOSITORY),"--endpoint-sha256",ENDPOINT],
                         cwd=tmp_path,env={"PATH":"/nonexistent","PYTHONPATH":str(Path(publisher.__file__).parents[1]),
                                           "GIT_ALLOW_PROTOCOL":""}, stdin=subprocess.DEVNULL,
                         capture_output=True,text=True,timeout=6)
        assert (p.returncode,p.stdout.strip(),p.stderr)==(rc,"b2_publication="+expected,"")
    assert before_checks==(ops,paths)
    with sqlite3.connect((b2/"snapshot.sqlite3").as_uri()+"?mode=ro",uri=True) as db:
        rows=db.execute("SELECT run_id,status,source_sha,generation,repository_id,endpoint_sha256 "
                        "FROM publisher_origins_v1 ORDER BY rowid").fetchall()
    assert rows==[(r["run_id"],r["status"],a["remote_ref"],bound.b2_connection_generation,REPOSITORY,ENDPOINT)
                  for r in (a,b)]
    for r in (aid,bid):
        for p in files(r):
            assert p.stat().st_mode & 0o777==0o600
            assert not any(s in p.read_text() for s in (token,SOURCE,CORE,"98-System/view.js"))
    assert paths==["repo","repo","repo","main","repo","repo","main"]  # includes existing pre-push privacy gate for A
    print("B2_HANDOFF_TRACE",json.dumps(dict(b2=["saved","no_changes"],distinct_b2_ids=True,
          same_private_commit=True,same_validated_p1_key=True,same_public_candidate=True,origin_rows=len(rows),
          authenticated_api_gets=paths,accepted_updates=1,public_send_attempts=2,sender="B",
          A_after_B=inspect(aid),B=inspect(bid),A_with_B_result="unconfirmed",
          A_records_unchanged=True,fresh_process_inspections=2,inspection_extra_git=0,inspection_extra_api=0),
          sort_keys=True))


@pytest.mark.parametrize("fault", ["already_present","lost_ack","readback_unavailable","superseded_after_read"])
def test_exact_candidate_without_both_dispatch_and_readback_is_not_our_update(connected, monkeypatch, fault):
    submit,base,bound,core,updates,_,ops,_=connected
    run=submit()["run_id"]
    cfg=replace(bound,b2_run_id=run)
    git_call=preview._git
    def dispatch(args, **opts):
        if args[0]=="push" and fault=="already_present":
            # Another fixture sender advances *exactly* the proposed SHA just
            # before our send. Our real receive-pack returns '=' and exit 0.
            git(opts["cwd"],"push","--no-verify",cfg.preview.core_url,args[-1])
        result=git_call(args,**opts)
        if args[0]=="push" and fault=="lost_ack":
            raise preview.PreviewError("fixture_lost_ack")
        return result
    monkeypatch.setattr(preview,"_git",dispatch)
    readback=delivery._readback
    def read(*args,**opts):
        verified=readback(*args,**opts)
        if fault=="readback_unavailable":
            return False
        if fault=="superseded_after_read":
            assert submit()["status"]=="no_changes"
        return verified
    monkeypatch.setattr(delivery,"_readback",read)
    if fault=="superseded_after_read":
        with pytest.raises(delivery.DeliveryError,match="b2_origin_unavailable"):
            delivery.deliver_disposable_fixture(cfg)
    else:
        sent=delivery.deliver_disposable_fixture(cfg)
        assert sent.status=="unknown" and not sent.attributed_update
        assert git(core,"rev-parse","main")==sent.candidate_sha
        monkeypatch.setattr(delivery,"_readback",readback)
        late=delivery.deliver_disposable_fixture(cfg)
        assert late.status=="ref_match_only" and not late.attributed_update
    assert ops.count("push")==1 and len(updates.read_text().splitlines())==1
    state=publisher.publication_state(base.b2_state,base.preview.state_dir,run_id=run,
                                      repository_id=REPOSITORY,endpoint_sha256=ENDPOINT)
    assert state=="unconfirmed"


def test_bound_result_contradicting_its_own_intent_is_not_reused(connected,monkeypatch):
    submit,base,bound,*_=connected
    run=submit()["run_id"]
    cfg=replace(bound,b2_run_id=run)
    assert delivery.deliver_disposable_fixture(cfg).attributed_update
    leaf=cfg.preview.state_dir/"deliveries"/run/"result.json"
    leaf.rename(leaf.with_suffix(".retained"))
    value=json.loads(leaf.with_suffix(".retained").read_bytes())
    value["core_before_sha"]="1"*40
    preview._atomic_receipt(leaf,value)
    monkeypatch.setattr(preview,"_git",lambda *a,**kw:pytest.fail("no send/readback for contradictory evidence"))
    assert publisher.publication_state(base.b2_state,base.preview.state_dir,run_id=run,
                                      repository_id=REPOSITORY,endpoint_sha256=ENDPOINT)=="unconfirmed"
    with pytest.raises(delivery.DeliveryError,match="invalid_delivery_receipt"):
        delivery.deliver_disposable_fixture(cfg)
