"""Enrolled synthetic B2 completion; only the B2 adapter result is substituted.

The normal B2 job, before/after TLS origin checks, transaction and notification
are real. The Publisher's private transport MUST NOT use file:// rewriting.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import uuid

import pytest

from fixture_511_https_git import smart_source
from obsidian_automation import local_publication_preview as preview, snapshot_app
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.snapshot_setup import SetupStore
from test_local_publication_delivery import fixture, git
from test_snapshot_setup import sample

CORE = "https://github.com/upiscium/ObsidianCore.git"
RID = 511


@pytest.fixture
def enrolled(fixture, tmp_path, monkeypatch):
    cfg = fixture["config"]
    state = cfg.preview.state_dir
    state.mkdir(mode=0o700)
    with smart_source(tmp_path, fixture["source_git"], repository_id=RID) as server:
        monkeypatch.setenv("SSL_CERT_FILE", str(server.ca_file))
        endpoint = sha256(server.url.encode()).hexdigest()
        store = SetupStore(cfg.b2_state, obscure=lambda _:"fixture")
        assert store.save(dict(sample(), git_url=server.url, git_token=server.writer_token), probed=True)
        # The prior test covers the B2 Vault adapter. Here use its synthetic
        # verified completion; no B2 permission or credential enters P1.
        def snapshot(_connections, *, settle_seconds):
            return lambda run_id: ("saved","verify",git(fixture["source_git"],"rev-parse","main"))
        monkeypatch.setattr(snapshot_app,"SnapshotAdapter",snapshot)
        runner = snapshot_app.make_snapshot_runner(store,None,repository_id=RID,endpoint_sha256=endpoint)
        job = SnapshotJob(cfg.b2_state,runner,connection_generation=store.generation(),
                          origin_sink=snapshot_app.make_origin_sink(cfg.b2_state,state,RID,endpoint))
        with closing(job):
            def submit():
                kind,row=job.submit(uuid.uuid4().hex)
                assert kind=="accepted"
                job._worker.join(8);assert not job._worker.is_alive()
                rid=row["run_id"]
                assert (state/"b2-handoffs"/rid/"source.json").is_file()
                return rid
            rid=submit()
            assert all(e["authenticated"] and e["kind"] in ("repo","branch") for e in server.events)
            server.events.clear()
            profile_dir=tmp_path/"source-reader-only"
            profile_dir.mkdir(mode=0o700)
            profile=profile_dir/"gitea-read.json"
            fd=os.open(profile,os.O_WRONLY | os.O_CREAT | os.O_EXCL,0o600)
            with os.fdopen(fd,"w") as f:
                json.dump({"version":1,"repository_id":RID,"endpoint_sha256":endpoint,
                           "username":server.username,"token":server.token},f)
            # CA is a trust anchor only. No ambient verification-disable flag.
            env=preview._git_env
            def public_env(home,*,fixture:bool):
                clean=env(home,fixture=fixture)
                # Route ONLY the public Core baseline to a separate synthetic bare
                # repo; private-source requests keep their checked HTTPS URL.
                i=int(clean["GIT_CONFIG_COUNT"])
                clean.update({f"GIT_CONFIG_KEY_{i}":"url."+cfg.preview.core_url+".insteadOf",
                              f"GIT_CONFIG_VALUE_{i}":CORE,"GIT_CONFIG_COUNT":str(i+1),
                              "GIT_SSL_CAINFO":str(server.ca_file),"GIT_ALLOW_PROTOCOL":"https:file"})
                return clean
            monkeypatch.setattr(preview,"_git_env",public_env)
            yield dict(server=server, source=fixture["source_git"], core=fixture["core_git"],
                       source_work=fixture["source"],core_work=fixture["core"], b2=cfg.b2_state, run=rid, submit=submit,
                       state=state, reader=profile_dir, profile=profile, endpoint=endpoint, sha=fixture["source_sha"],
                       config=replace(cfg.preview,source_url=server.url,core_url=CORE,allow_file_fixture=False))
