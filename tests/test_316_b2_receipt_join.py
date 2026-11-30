"""#316/#511: only matching, run-bound records can be reused as historical evidence."""
import json
from dataclasses import replace

import pytest

from obsidian_automation import local_publication_delivery as delivery
from obsidian_automation import local_publication_preview as preview
from test_local_publication_delivery import advance, config_result, fixture, git, seed_snapshot, state_path


def read(path):
    return json.loads(path.read_bytes())


def write(path, obj):
    path.write_text(json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n")
    path.chmod(0o600)


def require_refusal(fx, monkeypatch):
    """An incomplete join is neither a verified history lookup nor permission to send."""
    directory = state_path(fx)
    frozen = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    with monkeypatch.context() as mp:
        mp.setattr(preview, "_git", lambda *_a, **_kw: pytest.fail("unexpected Git on invalid join"))
        with pytest.raises(delivery.DeliveryError, match="invalid_delivery_receipt|delivery_authority_changed"):
            config_result(fx)
    assert {p.name: p.read_bytes() for p in directory.glob("*.json")} == frozen


@pytest.mark.parametrize("field,value", [
    ("candidate_sha", "f" * 40), ("core_before_sha", "e" * 40), ("run_key", "d" * 64),
    ("run_id", "b" * 32), ("status", "no_changes_verified"), ("version", True),
])
def test_result_is_for_the_exact_frozen_intent(fixture, monkeypatch, field, value):
    assert config_result(fixture).status == "published_verified"
    result = state_path(fixture) / "result.json"
    record = read(result)
    assert record[field] != value or type(record[field]) is not type(value)
    write(result, {**record, field: value})
    require_refusal(fixture, monkeypatch)


@pytest.mark.parametrize("mismatch", [
    "intent_missing", "intent_not_started", "preview_missing", "preview_other_candidate",
    "preview_other_source", "stale_key_in_all_records",
])
def test_incomplete_preview_to_intent_join_is_not_a_verified_delivery(fixture, monkeypatch, mismatch):
    cfg = fixture["config"]
    assert config_result(fixture).status == "published_verified"
    intent_path = state_path(fixture) / "intent.json"
    result_path = state_path(fixture) / "result.json"
    intent = read(intent_path)
    receipt = cfg.preview.state_dir / "receipts" / f"{intent['run_key']}.json"
    if mismatch == "intent_missing":
        intent_path.rename(intent_path.with_suffix(".held"))
    elif mismatch == "intent_not_started":
        write(intent_path, {**intent, "status": "unknown"})
    elif mismatch == "preview_missing":
        receipt.rename(receipt.with_suffix(".held"))
    elif mismatch in ("preview_other_candidate", "preview_other_source"):
        name = "candidate_sha" if mismatch == "preview_other_candidate" else "source_sha"
        write(receipt, {**read(receipt), name: "f"*40})
    else:
        # Consistent filenames/links are not proof of the key's source/base/policy/revision.
        other = "f"*64
        assert other != intent["run_key"]
        write(receipt.with_name(other + ".json"), {**read(receipt), "run_key": other})
        for path in (intent_path, result_path):
            write(path, {**read(path), "run_key": other})
    require_refusal(fixture, monkeypatch)


@pytest.mark.parametrize("leaf,change", [
    ("reconcile.json", {"candidate_sha": "e"*40}),
    ("result.json", {"run_id": "b"*32}),
    ("result.json", {"status": "blocked_conflict"}),
])
def test_reconciliation_does_not_hide_a_contradictory_record(fixture, monkeypatch, leaf, change):
    with monkeypatch.context() as mp:
        mp.setattr(delivery, "_readback", lambda *a, **kw: False)
        assert config_result(fixture).status == "unknown"  # real push; unavailable first comparison
    assert config_result(fixture).status == "reconciled_verified"
    path = state_path(fixture) / leaf
    write(path, {**read(path), **change})
    require_refusal(fixture, monkeypatch)


def test_intent_without_result_still_needs_its_own_readback(fixture, monkeypatch):
    """A crash can legitimately leave no result file; it is not success or a resend grant."""
    with monkeypatch.context() as mp:
        # Simulate losing the process immediately before it writes result.json.
        def interrupted(*a, **kw):
            raise InterruptedError
        mp.setattr(delivery, "_result_saved", interrupted)
        with pytest.raises(InterruptedError):
            config_result(fixture)
    directory = state_path(fixture)
    assert not (directory / "result.json").exists()
    intent = read(directory / "intent.json")
    assert git(fixture["core_git"], "rev-parse", "main") == intent["candidate_sha"]
    trace = []
    original = preview._git

    def observe(args, **kw):
        trace.append(args)
        assert args[0] != "push"
        return original(args, **kw)

    monkeypatch.setattr(preview, "_git", observe)
    assert config_result(fixture).status == "reconciled_verified"
    assert sum(a[0] == "clone" and "--bare" in a for a in trace) == 1
    assert sum(a[0] == "ls-remote" for a in trace) == 1
    assert read(directory / "reconcile.json") == {**intent, "status": "reconciled_verified"}
    trace.clear()
    assert config_result(fixture).status == "already_published_verified"
    assert not trace and not (directory / "result.json").exists()


def test_another_runs_genuine_noop_receipt_is_not_this_runs_receipt(fixture, monkeypatch):
    cfg = fixture["config"]
    sha = advance(fixture["source"], "98-System/view.js", "old\n")

    def noop():
        run = seed_snapshot(cfg.b2_state, sha, status="no_changes")
        config = replace(cfg, b2_run_id=run)
        assert delivery.deliver_disposable_fixture(config).status == "no_changes_verified"
        return config, cfg.preview.state_dir / "deliveries" / run / "result.json"

    _, a_path = noop()
    latest, b_path = noop()
    assert read(b_path) == {**read(a_path), "run_id": latest.b2_run_id}
    assert read(a_path)["run_id"] != latest.b2_run_id
    b_path.write_bytes(a_path.read_bytes())
    require_refusal({"config": latest}, monkeypatch)


def test_missing_p1_receipt_cannot_admit_a_new_delivery(fixture, monkeypatch):
    prepare = preview.prepare_local_preview

    def lose_receipt(evidence, cfg):
        result = prepare(evidence, cfg)
        path = cfg.state_dir / "receipts" / f"{result.run_key}.json"
        path.rename(path.with_suffix(".held"))
        return result

    monkeypatch.setattr(preview, "prepare_local_preview", lose_receipt)
    with pytest.raises(delivery.DeliveryError, match="invalid_delivery_receipt"):
        config_result(fixture)
    assert not state_path(fixture).exists()
    assert git(fixture["core_git"], "rev-parse", "main") == fixture["core_sha"]


def test_later_admission_with_earlier_clock_does_not_authorize_either_snapshot(fixture, monkeypatch):
    cfg = fixture["config"]
    # The Snapshot status view sorts by 'created'. The single owner's later
    # insertion contradicts that order; don't choose either run for a push.
    other = seed_snapshot(cfg.b2_state, fixture["source_sha"], status="no_changes", clock=lambda: 1.0)
    monkeypatch.setattr(preview, "_git", lambda *a, **kw: pytest.fail("ambiguous latest B2 admission"))
    for run in (cfg.b2_run_id, other):
        with pytest.raises(delivery.DeliveryError, match="b2_not_latest"):
            delivery.deliver_disposable_fixture(replace(cfg, b2_run_id=run))
    assert not cfg.preview.state_dir.exists()


def test_new_admission_during_final_ref_checks_prevents_the_old_push(fixture, monkeypatch):
    cfg = fixture["config"]
    directory = state_path(fixture)
    source_sha = fixture["source_sha"]
    remote_head = preview._remote_head
    git_cmd = preview._git

    def head(url, **kw):
        oid = remote_head(url, **kw)
        if url == cfg.preview.core_url and (directory / "intent.json").exists():
            seed_snapshot(cfg.b2_state, source_sha, status="no_changes")
        return oid

    def no_push(args, **kw):
        assert args[0] != "push"
        return git_cmd(args, **kw)

    monkeypatch.setattr(preview, "_remote_head", head)
    monkeypatch.setattr(preview, "_git", no_push)
    with pytest.raises(delivery.DeliveryError, match="b2_not_latest"):
        config_result(fixture)
    assert read(directory / "intent.json")["status"] == "started"
    assert not (directory / "result.json").exists()
    assert git(fixture["core_git"], "rev-parse", "main") == fixture["core_sha"]


@pytest.mark.parametrize("boundary", ["before_delivery_lock", "during_readback"])
def test_superseded_run_cannot_finish_reconciliation(fixture, monkeypatch, boundary):
    cfg = fixture["config"]
    directory = state_path(fixture)
    # A has an unknown outcome. Arrange a legitimate later match of its SHA.
    # At the first boundary, B will do the matching push (before A's lock).
    real_git = preview._git
    def no_push(args, **kw):
        if args[0] == "push":
            raise preview.PreviewError("unknown")
        return real_git(args, **kw)

    with monkeypatch.context() as mp:
        if boundary == "before_delivery_lock":
            mp.setattr(preview, "_git", no_push)
        else:
            mp.setattr(delivery, "_readback", lambda *a, **kw: False)
        a = config_result(fixture)
    assert a.status == "unknown"
    frozen = {p.name: p.read_bytes() for p in directory.iterdir()}
    if boundary == "before_delivery_lock":
        first_read = delivery.read_verified_b2_run
        def after_selection(*args, **kw):
            evidence = first_read(*args, **kw)
            monkeypatch.setattr(delivery, "read_verified_b2_run", first_read)
            b = seed_snapshot(cfg.b2_state, a.source_sha, status="no_changes")
            sent = delivery.deliver_disposable_fixture(replace(cfg, b2_run_id=b))
            assert sent.status == "published_verified" and sent.candidate_sha == a.candidate_sha
            return evidence
        monkeypatch.setattr(delivery, "read_verified_b2_run", after_selection)
    else:
        readback = delivery._readback
        def after_comparison(*args, **kw):
            assert readback(*args, **kw)  # the exact ref matches, but B2 has advanced
            seed_snapshot(cfg.b2_state, a.source_sha, status="no_changes")
            return True
        monkeypatch.setattr(delivery, "_readback", after_comparison)
    with pytest.raises(delivery.DeliveryError, match="b2_not_latest"):
        config_result(fixture)
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == frozen
