"""A local admission failure is not a failed CAS, another promotion, or evidence of Live state."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json

import pytest

from obsidian_automation import core_audit_status_file as slots
from obsidian_automation import managed_promotion_deployment as managed
from obsidian_automation import promotion_deployment as deployment
from obsidian_automation.core_audit_observation import (
    CoreAuditObservation, CorePolicyMismatch, POLICY_MISMATCH_REASON, project_core_audit,
)
from obsidian_automation.core_ordered_observation import CoreOrderedObservation
from obsidian_automation.core_promotion_transport import PromotionTransportError, load_checkpoint
from test_317_core_audit_status import status_dir
from test_317_ordered_dashboard import _serving
from test_317_ordered_witness import cycle
from test_admin_dashboard import response


def change_policy(opts):
    policy = opts["config_path"]
    old = policy.read_bytes()
    new = old.replace(b'exclude = []', b'exclude = ["98-System/paused/**"]')
    assert old != new
    policy.write_bytes(new)
    return old


def test_stop_before_initial_plan_records_both_different_commits_under_lock(cycle, status_dir):
    opts, dav, a, b, _, cp = cycle
    directory, fd, uid = status_dir
    old = change_policy(opts)
    saved = cp.read_bytes()
    calls = []

    def sink(e):
        with pytest.raises(deployment.PromotionDeploymentError, match="already_running"):
            with deployment._production_lock(opts["state_root"] / "promotion.lock"):
                pytest.fail("stop delivery not inside original producer lock")
        slots._write_policy_at(fd, uid, e)
        calls.append(e)

    with pytest.raises(deployment.CheckpointPolicyMismatch) as caught:
        managed.run_promotion_cycle(**opts, policy_mismatch_sink=sink)
    assert caught.value.delivery == "recorded" and len(calls) == 1
    assert calls[0] == slots._read_policy_at(fd, uid)
    assert (calls[0].checkpoint_commit, calls[0].source_commit) == (a, b)
    assert dav.requests == [] and saved == cp.read_bytes()
    assert not list((opts["state_root"]/"plans").iterdir()) and not list((opts["state_root"]/"receipts").iterdir())
    assert {p.name for p in directory.iterdir()} == {slots._POLICY_LEAF}

    # Only this test explicitly restores the policy, then requests a new promotion.
    # Its success/audit neither erases the stop history nor updates its observation time.
    leaf = directory / slots._POLICY_LEAF
    before = leaf.stat().st_ino, leaf.stat().st_mtime_ns, leaf.read_bytes()
    opts["config_path"].write_bytes(old)
    followup = managed.run_promotion_cycle(**opts, ordered_sink=lambda e: slots._write_ordered_at(fd, uid, e),
                                           policy_mismatch_sink=lambda _: pytest.fail("not a policy stop"))
    assert followup.ordered_delivery == "recorded" and load_checkpoint(cp).last_observed_core_commit == b
    audit = managed.run_promotion_cycle(**opts, audit_sink=lambda e: slots._write_at(fd, uid, e),
                                        ordered_sink=lambda _: pytest.fail("not a new promotion"),
                                        policy_mismatch_sink=lambda _: pytest.fail("not a policy stop"))
    assert audit.result == "up_to_date" and before == (leaf.stat().st_ino, leaf.stat().st_mtime_ns, leaf.read_bytes())
    both = project_core_audit(audit.live_audit, ordered=followup.ordered_observation, policy_mismatch=calls[0])
    assert both["last_verified_promotion"]["head_commit"] == b and both["last_policy_mismatch"]["source_commit"] == b
    assert both["up_to_date"] is None


@pytest.mark.parametrize("failure", ["missing_checkpoint","invalid_checkpoint","wrong_policy_version","missing_policy","busy"])
def test_unrelated_failures_never_mint_a_policy_stop(cycle, failure):
    opts, dav, _, _, _, cp = cycle
    calls = []
    if failure == "missing_checkpoint":
        cp.rename(cp.with_suffix(".held"))
    elif failure == "missing_policy":
        opts["config_path"].rename(opts["config_path"].with_suffix(".held"))
    elif failure == "invalid_checkpoint":
        cp.write_bytes(b"not a checkpoint")
    elif failure == "wrong_policy_version":
        data = json.loads(cp.read_bytes())
        data["policy"]["version"] = "unsupported"
        cp.write_text(json.dumps(data))
    lock = deployment._production_lock(opts["state_root"]/"promotion.lock") if failure == "busy" else nullcontext()
    with lock, pytest.raises((deployment.PromotionDeploymentError, PromotionTransportError)) as err:
        managed.run_promotion_cycle(**opts, policy_mismatch_sink=calls.append)
    assert not isinstance(err.value, deployment.CheckpointPolicyMismatch)
    assert calls == [] and dav.requests == []


@pytest.mark.parametrize("failure_after_write", [False, True])
def test_delivery_error_never_retries_or_turns_stop_into_success(cycle, status_dir, failure_after_write):
    opts, dav, _, _, _, cp = cycle
    directory, fd, uid = status_dir
    change_policy(opts)
    before, calls = cp.read_bytes(), []
    def sink(e):
        calls.append(e)
        if failure_after_write:
            slots._write_policy_at(fd, uid, e)
        raise OSError("private fixture diagnostic")
    with pytest.raises(deployment.CheckpointPolicyMismatch) as stopped:
        managed.run_promotion_cycle(**opts, policy_mismatch_sink=sink)
    assert stopped.value.delivery == "unavailable" and "private" not in str(stopped.value)
    assert (directory/slots._POLICY_LEAF).exists() == failure_after_write
    assert len(calls) == 1 and cp.read_bytes() == before and dav.requests == []


def test_policy_changed_between_locks_stops_before_first_audit_get(cycle, monkeypatch):
    opts, dav, _, head, _, cp = cycle
    assert managed.run_promotion_cycle(**opts).head_commit == head
    saved, n = cp.read_bytes(), len(dav.requests)
    actual = deployment.run_promotion_cycle
    def before_audit(**kwargs):
        result = actual(**kwargs)
        assert result.result == "up_to_date"
        change_policy(opts)
        return result
    monkeypatch.setattr(deployment, "run_promotion_cycle", before_audit)
    events = []
    with pytest.raises(deployment.CheckpointPolicyMismatch) as err:
        managed.run_promotion_cycle(**opts, policy_mismatch_sink=events.append,
                                    audit_sink=lambda _: pytest.fail("audit never ran"))
    assert err.value.delivery == "recorded" and len(events) == 1
    assert (events[0].checkpoint_commit,events[0].source_commit) == (head,head)
    assert cp.read_bytes() == saved and len(dav.requests) == n


def test_change_after_audit_started_is_not_a_before_live_policy_stop(cycle, monkeypatch):
    opts, dav, _, head, _, cp = cycle
    assert managed.run_promotion_cycle(**opts).head_commit == head
    saved, n = cp.read_bytes(), len(dav.requests)
    real_audit = managed.audit_live
    def change_after_read(**kwargs):
        plan = real_audit(**kwargs)
        change_policy(opts)
        return plan
    monkeypatch.setattr(managed,"audit_live",change_after_read)
    events = []
    with pytest.raises(managed.ReconciliationError, match="changed_during_live_audit"):
        managed.run_promotion_cycle(**opts, policy_mismatch_sink=events.append,
                                    audit_sink=lambda _:pytest.fail("untrusted audit"))
    assert not events and [m for m,_,_ in dav.requests[n:]] == ["GET"] and cp.read_bytes() == saved


@pytest.mark.parametrize("flags,enabled", [([],False),(["--core-audit-status"],False),
                                            (["--core-audit-status","--core-ordered-status"],True)])
def test_earlier_cli_modes_do_not_publish_on_policy_stop(cycle, flags, enabled, monkeypatch, capsys):
    opts, dav, _, _, _, _ = cycle
    calls = []
    change_policy(opts)
    monkeypatch.setattr(slots,"record_last_policy_mismatch",calls.append)
    run = managed.run_promotion_cycle
    monkeypatch.setattr(managed,"run_promotion_cycle",lambda **kwargs:run(**{**kwargs, **opts}))
    assert managed.main(flags)==2
    out = capsys.readouterr()
    assert out.out == "" and len(calls)==int(enabled) and not dav.requests
    assert out.err.strip() == (f"error: {POLICY_MISMATCH_REASON}; policy_mismatch_delivery=recorded" if enabled
                                else "error: promotion or Live audit failed; no convergence claimed")


@pytest.mark.parametrize("age,age_class", [(-1,None),(0,"fresh"),(899,"fresh"),(900,"stale"),(86400,"stale")])
def test_local_history_has_its_own_freshness_and_never_mints_verified_effect(age,age_class):
    now = datetime(2026,11,22,tzinfo=timezone.utc)
    result = project_core_audit(None, now=now, policy_mismatch=CorePolicyMismatch(
        now-timedelta(seconds=age),"a"*40,"a"*40))
    assert result["result"]=="unknown" and result["freshness"]=="unavailable"
    assert result["up_to_date"] is result["last_verified_promotion"] is result["last_promotion_conflict"] is None
    if age_class is None:
        assert result["last_policy_mismatch"] is None
    else:
        assert result["last_policy_mismatch"]["freshness"] == age_class


def test_malformed_or_failed_reader_is_not_a_policy_event_or_a_status_failure():
    now = datetime.now(timezone.utc)
    audit = CoreAuditObservation(now-timedelta(seconds=5), "a"*40, "1"*64, 1, 0, "2"*64)
    success = CoreOrderedObservation(now-timedelta(seconds=10), "b"*40, "a"*40, "2"*64, "3"*64, 1, 0, 0)
    def fail():
        raise ValueError("private synthetic diagnostic")
    for reader in (fail, lambda: {"reason":POLICY_MISMATCH_REASON,"private":"private synthetic diagnostic"},
                   lambda: CorePolicyMismatch(datetime.now(), "a"*40,"b"*40),
                   lambda: CorePolicyMismatch(datetime.now(timezone.utc), "a"*39,"b"*40)):
        with _serving(core_policy_observer=reader, core_observer=lambda:audit, core_ordered_observer=lambda:success) as app:
            code, _, raw = response(app)
            assert code == 200 and b"private synthetic diagnostic" not in raw
            view=json.loads(raw)
            assert view["services"] and view["core_promotion"]["last_policy_mismatch"] is None
            assert view["core_promotion"]["last_verified_promotion"]["head_commit"] == "a"*40


def test_stale_audit_cannot_hide_new_local_stop_or_supply_current_success():
    now = datetime(2026, 11, 22, tzinfo=timezone.utc)
    audit = CoreAuditObservation(now-timedelta(minutes=15), "a"*40, "1"*64, 1, 0, "2"*64)
    success = CoreOrderedObservation(now-timedelta(minutes=16), "b"*40, "a"*40, "2"*64, "3"*64, 1, 0, 0)
    result = project_core_audit(audit, now=now, ordered=success, policy_mismatch=CorePolicyMismatch(now,"a"*40,"a"*40))
    assert result["freshness"] == "stale" and result["last_policy_mismatch"]["freshness"] == "fresh"
    assert result["result"] == "unknown" and result["last_verified_promotion"] is result["up_to_date"] is None
