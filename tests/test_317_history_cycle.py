"""Checkpoint-history observations are passive and never authorize promotion."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from obsidian_automation import core_checkpoint_history, core_audit_status_file, core_promotion
from obsidian_automation import managed_promotion_deployment as managed
from obsidian_automation import promotion_deployment as deployment
from obsidian_automation.core_audit_observation import CoreCheckpointHistory, project_core_audit
from obsidian_automation.core_promotion_transport import PromotionTransportError, load_checkpoint
from test_317_core_audit_status import status_dir
from test_317_ordered_witness import cycle
from test_promotion_deployment import _git


def test_pending_descendant_history_does_not_interfere_with_conditional_promotion(cycle, monkeypatch):
    args, dav, base, head, after, checkpoint = cycle
    monkeypatch.setattr(core_checkpoint_history, "MAX_ABSENCE_COMMITS", 1)
    calls = []

    def history(event):
        with pytest.raises(deployment.PromotionDeploymentError, match="already_running"):
            with deployment._production_lock(args["state_root"] / "promotion.lock"):
                pytest.fail("history must be delivered under the original producer lock")
        calls.append((event, load_checkpoint(checkpoint), list(dav.requests)))

    result = managed.run_promotion_cycle(**args, checkpoint_history_sink=history)
    assert result.result == "promoted"
    assert len(calls) == 1 and calls[0][0].relation == "pending_descendant"
    assert calls[0][0].checkpoint_commit == base
    assert calls[0][0].source_commit == head
    assert calls[0][1].last_observed_core_commit == base
    assert calls[0][2] == []
    assert load_checkpoint(checkpoint).last_observed_core_commit == head
    assert dav.files["98-System/task.js"] == after
    assert [method for method, _, _ in dav.requests] == ["GET", "PUT", "GET"]
    assert dav.puts[0][2]["If-Match"] == '"v1"'

    # Once the checkpoint has advanced, the audit is a GET-only equal-revision
    # comparison; it cannot replay the promotion.
    dav.requests.clear()
    again = managed.run_promotion_cycle(**args, checkpoint_history_sink=history)
    assert again.result == "up_to_date"
    assert len(calls) == 2 and calls[-1][0].relation == "same_revision" and not calls[-1][2]
    assert [method for method, _, _ in dav.requests] == ["GET"]


def test_history_sink_failure_is_passive_and_does_not_retry(cycle):
    args, dav, _, head, after, checkpoint = cycle

    def broken(_):
        raise OSError("private handoff unavailable")

    result = managed.run_promotion_cycle(**args, checkpoint_history_sink=broken)
    assert result.result == "promoted"
    assert result.history_delivery == "unavailable"
    assert load_checkpoint(checkpoint).last_observed_core_commit == head
    assert dav.files["98-System/task.js"] == after
    assert [method for method, _, _ in dav.requests] == ["GET", "PUT", "GET"]


def test_typed_history_check_failure_is_unverified_and_never_authorizes(cycle, monkeypatch):
    args, dav, base, head, _, checkpoint = cycle

    def refused(*_a, **_kw):
        raise core_promotion.HistoryCheckFailed("not an ancestor")

    monkeypatch.setattr(deployment, "build_promotion_plan", refused)
    monkeypatch.setattr(deployment, "_read_password", lambda *_: pytest.fail("stopped before credential read"))
    monkeypatch.setattr(deployment, "qualify_absence", lambda *a, **kw: pytest.fail("not a negative predicate"))
    before = checkpoint.read_bytes()
    observations = []
    with pytest.raises(deployment.CheckpointHistoryRefusal) as stopped:
        managed.run_promotion_cycle(**args, checkpoint_history_sink=observations.append)
    assert stopped.value.delivery == "recorded" and stopped.value.relation == "unverified"
    assert [(e.relation, e.checkpoint_commit, e.source_commit) for e in observations] == [("unverified", base, head)]
    assert checkpoint.read_bytes() == before and load_checkpoint(checkpoint).last_observed_core_commit == base
    for d in ("plans", "receipts"):
        assert not list((args["state_root"] / d).iterdir())
    assert dav.requests == []


def test_real_shallow_boundary_is_not_evidence_of_missing_checkpoint(cycle, monkeypatch):
    args, dav, a, b, _, cp = cycle
    core = args["state_root"] / "ObsidianCore"
    assert _git(core, "rev-list", b).splitlines() == [b, a]
    # A shallow boundary hiding a *real* ancestor. The object still exists.
    with (core/".git/shallow").open("x") as f:
        f.write(b+"\n")
    monkeypatch.setattr(deployment, "_read_password", lambda *_: pytest.fail("must stop before DAV credentials"))
    records = []
    saved = cp.read_bytes()
    with pytest.raises(deployment.CheckpointHistoryRefusal) as stop:
        managed.run_promotion_cycle(**args, checkpoint_history_sink=records.append)
    assert _git(core, "rev-parse", "--is-shallow-repository") == "true" and _git(core, "cat-file", "-t", a) == "commit"
    assert [e.relation for e in records] == ["unverified"] and stop.value.relation == "unverified"
    assert (records[0].checkpoint_commit, records[0].source_commit) == (a,b)
    assert cp.read_bytes() == saved and dav.requests == []


@pytest.mark.parametrize("after_rename", [False, True])
def test_rewound_source_stays_refused_even_if_reporting_failed(cycle, status_dir, monkeypatch, after_rename):
    args, dav, a, b, _, cp = cycle
    directory, fd, uid = status_dir
    assert managed.run_promotion_cycle(**args).result == "promoted"
    n, saved = len(dav.requests), cp.read_bytes()
    # Preserve B and point the *fixture's bare remote* back to A. Both objects
    # exist locally; the question is B reachable FROM A, not the other direction.
    bare = Path(args["repository_url"])
    _git(bare, "update-ref", "refs/fixture/original-tip", b)
    _git(bare, "update-ref", "refs/heads/main", a, b)
    monkeypatch.setattr(deployment, "_read_password", lambda *_: pytest.fail("not a candidate for transport"))
    calls = []
    def failed_sink(e):
        calls.append(e)
        if after_rename:
            core_audit_status_file._write_history_at(fd, uid, e)
        raise OSError("private synthetic delivery failure")
    with pytest.raises(deployment.CheckpointHistoryRefusal) as stop:
        managed.run_promotion_cycle(**args, checkpoint_history_sink=failed_sink)
    assert stop.value.relation == "base_not_in_fetched_history" and stop.value.delivery == "unavailable"
    assert [(e.relation,e.checkpoint_commit,e.source_commit) for e in calls] == [("base_not_in_fetched_history", b, a)]
    assert (directory / core_audit_status_file._HISTORY_LEAF).exists() is after_rename
    assert load_checkpoint(cp).last_observed_core_commit == b and cp.read_bytes() == saved and len(dav.requests) == n


@pytest.mark.parametrize("failure", ["policy", "checkpoint", "no_checkpoint", "source_fetch"])
def test_invalid_inputs_do_not_emit_checkpoint_history(cycle, monkeypatch, failure):
    args, dav, _, _, _, checkpoint = cycle
    observations = []
    if failure == "policy":
        args["config_path"].write_text(args["config_path"].read_text() + "\n# a different policy digest\n")
    elif failure == "checkpoint":
        checkpoint.write_text("invalid checkpoint")
    elif failure == "no_checkpoint":
        checkpoint.rename(checkpoint.with_suffix(".held"))
    else:
        run_git = args["git_runner"]
        def unavailable(argv, cwd):
            if argv[0] == "fetch":
                raise deployment.PromotionDeploymentError("synthetic source unavailable")
            return run_git(argv, cwd)
        args = dict(args, git_runner=unavailable)
    with pytest.raises((deployment.PromotionDeploymentError, PromotionTransportError)) as refusal:
        managed.run_promotion_cycle(**args, checkpoint_history_sink=observations.append)
    assert not isinstance(refusal.value, deployment.CheckpointHistoryRefusal)
    assert not observations and not dav.requests


@pytest.mark.parametrize("flags", [[], ["--core-audit-status"]])
def test_disabled_history_never_opens_slot_or_walks_refused_graph(cycle, monkeypatch, flags):
    opts, dav, _, _, _, _ = cycle
    def refused(*args, **kw):
        raise core_promotion.NotAncestor("not an ancestor")
    def unexpected(*args, **kw):
        pytest.fail("history not enabled")
    run = managed.run_promotion_cycle
    monkeypatch.setattr(deployment, "build_promotion_plan", refused)
    monkeypatch.setattr(deployment, "qualify_absence", unexpected)
    monkeypatch.setattr(core_audit_status_file, "record_checkpoint_history", unexpected)
    monkeypatch.setattr(managed, "run_promotion_cycle", lambda **kw: run(**{**kw, **opts}))
    assert managed.main(flags) == 2 and not dav.requests


def test_unknown_or_old_history_is_neither_live_convergence_nor_absence_of_base():
    now = datetime(2026, 11, 22, tzinfo=timezone.utc)
    for relation, age, expect in (("unverified", 0, "fresh"), ("pending_descendant", 900, "stale")):
        record = CoreCheckpointHistory(now-timedelta(seconds=age), "a"*40, "b"*40, relation)
        view = project_core_audit(None, now=now, checkpoint_history=record)
        assert view["last_checkpoint_check"]["relation"] == relation
        assert view["last_checkpoint_check"]["freshness"] == expect
        assert view["last_verified_promotion"] is view["up_to_date"] is None and view["result"] == "unknown"
    for relation, a, b in (("pending_descendant", "a", "a"), ("base_not_in_fetched_history", "a", "a"),
                            ("same_revision", "a", "b"), ("unsupported", "a", "b")):
        record = CoreCheckpointHistory(now, a*40, b*40, relation)
        assert project_core_audit(None, now=now, checkpoint_history=record)["last_checkpoint_check"] is None
