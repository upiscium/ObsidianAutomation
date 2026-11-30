"""#316: distinct B2 SQLite runs can share even the exact same P1 candidate."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
import sqlite3

import pytest

from obsidian_automation import github_publication_check as public
from obsidian_automation import github_publication_status_file as public_store
from obsidian_automation import local_publication_delivery as delivery, local_publication_preview as preview
from obsidian_automation.admin_dashboard import _StatusSingleFlight
from obsidian_automation.github_publication_status import PublicationHistory
from test_local_publication_delivery import advance, fixture, git, seed_snapshot


def b2_rows(cfg):
    with closing(sqlite3.connect((cfg.b2_state / "snapshot.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        return {r["run_id"]: dict(r) for r in db.execute("SELECT * FROM runs")}


def assert_join(cfg, row, result):
    """Inspect both sides independently, including the on-disk v1 input key."""
    assert result.run_id == row["run_id"] == cfg.b2_run_id
    assert row["stage"] == "verify" and row["completed"] >= row["created"]
    assert row["remote_ref"] == result.source_sha
    policy = sha256(cfg.preview.policy_path.read_bytes()).hexdigest()
    revision = cfg.preview.publisher_revision
    identity = {"version": 1, "source": row["remote_ref"], "core": result.core_before_sha,
                "policy": policy, "revision": revision}
    key = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    fields = {"version": 1, "run_key": key, "source_sha": row["remote_ref"], "core_before_sha": result.core_before_sha,
              "candidate_sha": result.candidate_sha, "policy_sha256": policy, "publisher_revision": revision}
    p1 = cfg.preview.state_dir / "receipts" / f"{key}.json"
    assert json.loads(p1.read_bytes()) == {**fields, "status": "candidate_prepared"}
    p2 = cfg.preview.state_dir / "deliveries" / row["run_id"]
    fields.update(run_id=row["run_id"], connection_generation=cfg.b2_connection_generation)
    assert json.loads((p2 / "intent.json").read_bytes()) == {**fields, "status": "started"}
    assert json.loads((p2 / "result.json").read_bytes()) == {**fields, "status": result.status}
    assert not (p2 / "reconcile.json").exists()
    return key


def public_match_without_run_identity(cfg, candidate, key, run_ids, monkeypatch):
    # Ask the *separate* #316 observer what it can say about this shared
    # candidate. Map ONLY its fixed public URL to the test's bare repo.
    git_cmd = preview._git
    remote_reads = []

    def local(args, **kw):
        assert args[0] not in ("push", "fetch")
        if args[0] in ("clone", "ls-remote"):
            assert args.count(public.PUBLIC_CORE) == 1
            args = [cfg.preview.core_url if a == public.PUBLIC_CORE else a for a in args]
            remote_reads.append(args[0])
        assert kw["env"]["GIT_ALLOW_PROTOCOL"] == "https"
        kw["env"] = {**kw["env"], "GIT_ALLOW_PROTOCOL": "file"}
        return git_cmd(args, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(preview, "_git", local)
        event = public.observe_public_ref(cfg.preview.state_dir / "runs" / key / "core",
                                        cfg.preview.policy_path, before=candidate.core_before_sha,
                                        candidate=candidate.candidate_sha, dispatch="push_returned")
    assert remote_reads == ["clone", "ls-remote"] and event.outcome == "matched"
    history = PublicationHistory(event, event)
    # No publisher dispatch identity in this bare ref comparison; B2 IDs
    # are not Actions IDs. A matching SHA cannot be upgraded to either run's effect.
    record = json.loads(public_store._serialize(history))
    assert record["latest"] == record["last_verified"]
    assert record["latest"]["candidate"] == candidate.candidate_sha
    assert record["latest"]["run_key"] is None and record["last_advanced"] is None
    assert record["latest"]["run_effect"] == "unconfirmed"
    with monkeypatch.context() as mp:
        mp.setattr(preview, "_git", lambda *a, **kw: pytest.fail("status must not run Git"))
        mp.setattr(delivery, "deliver_disposable_fixture", lambda *a, **kw: pytest.fail("status must not deliver"))
        code, raw = _StatusSingleFlight(lambda: [], lambda: {}, lambda: history).get()
    pipeline = json.loads(raw)["github_pipeline"]
    assert code == 200 and pipeline["public_projection"]["last_verified_ref_match"]["outcome"] == "matched"
    assert pipeline["public_projection"]["last_verified_success"] is None
    assert pipeline["last_verified_pipeline_success"] is None
    assert pipeline["active_incident"] == pipeline["retrying"] == "unknown"
    assert all(s.encode() not in raw for s in (*run_ids, key, candidate.source_sha, candidate.candidate_sha))
    return {"ref_check": event.outcome, "reads": remote_reads, "pipeline_success": pipeline["last_verified_pipeline_success"]}


@pytest.mark.parametrize("new_source", [False, True], ids=["shared-p1", "new-p1"])
def test_verified_b2_publisher_run_history(fixture, monkeypatch, new_source):
    cfg = fixture["config"]
    state, remote = cfg.preview.state_dir, fixture["core_git"]
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)

    git_cmd, readback = preview._git, delivery._readback
    trace, pushes, comparisons = [], [], []
    observing = False

    def record_git(args, **kw):
        trace.append(args[0])
        assert kw["env"]["GIT_ALLOW_PROTOCOL"] == "file"
        if args[0] == "push":
            assert args[1:-1] == ["--porcelain", "--no-verify", cfg.preview.core_url]
            try:
                reply = git_cmd(args, **kw)
            except preview.PreviewError:
                pushes.append((args[-1], "error"))
                raise
            pushes.append((args[-1], "returned"))
            return reply
        if observing and args[0] in ("clone", "ls-remote"):
            assert cfg.preview.core_url in args
            assert ("--bare" in args if args[0] == "clone" else args[-1] == "refs/heads/main")
            comparisons.append(args[0])
        return git_cmd(args, **kw)

    def compare(*args, **kw):
        nonlocal observing
        observing = True
        try:
            return readback(*args, **kw)
        finally:
            observing = False

    monkeypatch.setattr(preview, "_git", record_git)
    monkeypatch.setattr(delivery, "_readback", compare)
    a = delivery.deliver_disposable_fixture(cfg)
    rows_a = b2_rows(cfg)
    assert set(rows_a) == {a.run_id} and rows_a[a.run_id]["status"] == "saved"
    key_a = assert_join(cfg, rows_a[a.run_id], a)
    assert a.status == "unknown" and git(remote, "rev-parse", "main") == fixture["core_sha"] != a.candidate_sha
    assert pushes == [(a.candidate_sha + ":refs/heads/main", "error")] and comparisons == ["clone"]
    a_dir = state / "deliveries" / a.run_id
    frozen = {p.name: p.read_bytes() for p in a_dir.iterdir()}

    b_sha = advance(fixture["source"], "98-System/view.js", "different projected bytes\n") if new_source else a.source_sha
    b_status = "saved" if new_source else "no_changes"
    cfg_b = replace(cfg, b2_run_id=seed_snapshot(cfg.b2_state, b_sha, status=b_status))
    hook.write_text("#!/bin/sh\nexit 0\n")
    b = delivery.deliver_disposable_fixture(cfg_b)
    rows = b2_rows(cfg_b)
    assert a.run_id != b.run_id and set(rows) == {a.run_id, b.run_id}
    assert rows[a.run_id] == rows_a[a.run_id] and rows[b.run_id]["status"] == b_status
    assert rows[a.run_id]["request_id"] != rows[b.run_id]["request_id"]
    key_b = assert_join(cfg_b, rows[b.run_id], b)
    assert b.status == "published_verified" and git(remote, "rev-parse", "main") == b.candidate_sha
    assert git(remote, "rev-list", "--parents", "-n", "1", "main").split() == [b.candidate_sha, a.core_before_sha]
    assert pushes[1:] == [(b.candidate_sha + ":refs/heads/main", "returned")]
    assert comparisons == ["clone", "clone", "ls-remote"]
    assert (key_a != key_b) == new_source
    assert (a.source_sha != b.source_sha) == new_source
    assert (a.candidate_sha != b.candidate_sha) == new_source
    plans = list((state / "receipts").glob("*.json"))
    assert {p.stem for p in plans} == {key_a, key_b}

    before_replay = len(trace)
    with pytest.raises(delivery.DeliveryError, match="b2_not_latest"):
        delivery.deliver_disposable_fixture(cfg)
    assert delivery.deliver_disposable_fixture(cfg_b).status == "already_published_verified"
    replay_git = len(trace) - before_replay
    assert replay_git == 0
    public_observation = None if new_source else public_match_without_run_identity(cfg_b, b, key_b, rows, monkeypatch)
    assert {p.name: p.read_bytes() for p in a_dir.iterdir()} == frozen  # no reconcile.json for A
    print(json.dumps({"shared_candidate": a.candidate_sha == b.candidate_sha, "b2_runs": len(rows),
                      "p1_receipts": len(plans), "A": a.status, "B": b.status,
                      "p2_pushes": [status for _, status in pushes], "p2_readback_operations": comparisons,
                      "replay_git": replay_git, "A_reconciled": (a_dir / "reconcile.json").exists(),
                      "separate_public_observation": public_observation}))
