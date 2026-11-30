"""Actual ordered managed execution → witnessed receipt → later scoped audit → GET-only Dashboard."""
from collections import Counter
from dataclasses import replace
from datetime import timedelta
import json
import os

import pytest

from obsidian_automation import core_audit_status_file as handoff
from obsidian_automation import managed_promotion_deployment as managed
from obsidian_automation.core_audit_observation import project_core_audit
from obsidian_automation.core_ordered_witness import OrderedWitness
from obsidian_automation.core_promotion_transport import PromotionTransportConflict, PromotionTransportNetworkError, load_checkpoint
from obsidian_automation.promotion_bootstrap import bootstrap_production_checkpoint
from test_317_core_audit_status import status_dir
from test_317_ordered_dashboard import _serving
from test_admin_dashboard import response
from test_core_live_reconciliation import DAV, SECRET
from test_managed_promotion_transport import APPEARANCE_PATH, FakeDAV, _appearance, _base_remote, _execute, _fixture
from test_promotion_deployment import _local_git_runner, _policy, _remote_with_reviewed_change

REL = "98-System/task.js"


@pytest.fixture
def cycle(tmp_path):
    remote, base, head, before, after = _remote_with_reviewed_change(tmp_path)
    state, policy = tmp_path / "state", _policy(tmp_path)
    _, _, checkpoint = bootstrap_production_checkpoint(state_root=state, config_path=policy, core_commit=base,
                                                      repository_url=str(remote), git_runner=_local_git_runner)
    dav = DAV({REL:before})
    password = tmp_path / "password"
    password.write_text(SECRET)
    return dict(state_root=state, config_path=policy, repository_url=str(remote), git_runner=_local_git_runner,
                base_url="https://example.invalid/dav/Vault", username="synthetic", password_file=password,
                http_transport=dav), dav, base, head, after, checkpoint


@pytest.mark.parametrize("mode", ["applied", "recovered", "already_applied"])
def test_one_historical_verified_transition_not_a_current_convergence_badge(cycle, status_dir, mode):
    args, dav, base, head, after, checkpoint = cycle
    directory, fd, uid = status_dir
    def request(**kw):
        observed = dav(**kw)
        if mode == "recovered" and kw["method"] == "PUT":
            raise PromotionTransportNetworkError("lost response")
        return observed
    if mode == "already_applied":
        dav.files[REL] = after
    result = managed.run_promotion_cycle(**{**args, "http_transport":request},
                                         ordered_sink=lambda e: handoff._write_ordered_at(fd, uid, e))
    assert result.result == "promoted" and result.ordered_delivery == "recorded"
    event = handoff._read_ordered_at(fd, uid)
    assert event == result.ordered_observation and event.receipt_sha256 == result.receipt_sha256
    assert (event.base_commit, event.head_commit) == (base, head)
    assert load_checkpoint(checkpoint).last_observed_core_commit == head
    assert (event.applied, event.recovered, event.already_applied) == tuple(int(k == mode) for k in ("applied","recovered","already_applied"))
    methods = [m for m,_,_ in dav.requests]
    assert methods == (["GET"] if mode == "already_applied" else ["GET","PUT","GET"])
    if mode != "already_applied":
        assert dav.puts[0][2]["If-Match"] == '"v1"'

    # An audit *after* the ordered transaction may disagree with Live. It
    # must not replace the historical result or turn it into a green current state.
    dav.files[REL] = b"human edit"
    no_write = managed.run_promotion_cycle(**args, audit_sink=lambda e: handoff._write_at(fd,uid,e),
                                           ordered_sink=lambda _: pytest.fail("an audit is not a promotion"))
    assert no_write.result == "live_drift" and no_write.ordered_observation is None
    assert (directory / handoff._LEAF).exists() and json.loads((directory/handoff._LEAF).read_bytes())["version"] == 2
    before = len(dav.requests)
    with _serving(core_observer=lambda:handoff._read_at(fd,uid), core_ordered_observer=lambda:handoff._read_ordered_at(fd,uid)) as app:
        code, _, raw = response(app)
        assert code == 200
        view = json.loads(raw)["core_promotion"]
        assert view["up_to_date"] is None and view["result"] == "live_drift"
        historical = view["last_verified_promotion"]
        assert historical["head_commit"] == head and historical["scope"] == "ordered_core_changes"
        assert historical["result"] == ("verified_noop" if mode == "already_applied" else "verified_after_dispatch")
        assert historical[mode] == 1
        assert all(v.encode() not in raw for v in (event.scope_sha256, event.receipt_sha256, REL, SECRET, args["base_url"]))
    assert len(dav.requests) == before and dav.files[REL] == b"human edit"
    audit = handoff._read_at(fd,uid)
    for unrelated in (replace(audit, scope_sha256=None), replace(audit, scope_sha256="0"*64),
                      replace(audit, observed_at=event.verified_at-timedelta(seconds=1))):
        assert project_core_audit(unrelated, ordered=event)["last_verified_promotion"] is None
    assert project_core_audit(audit, ordered=event, now=audit.observed_at+timedelta(seconds=900))["last_verified_promotion"] is None
    print(json.dumps(dict(result=mode, ordered_dav=methods, later_audit=no_write.result, dashboard_extra_dav=0)))


@pytest.mark.parametrize("incomplete_at", ["preflight", "readback"])
def test_even_matching_bytes_without_proof_of_complete_get_do_not_mint_ordered_history(cycle, incomplete_at):
    args, dav, _, head, _, checkpoint = cycle
    def request(**kw):
        response = dav(**kw)
        if kw["method"] == "GET" and bool(dav.puts) == (incomplete_at == "readback"):
            return replace(response, complete_get=False)
        return response
    result = managed.run_promotion_cycle(**{**args, "http_transport":request},
                                         ordered_sink=lambda _: pytest.fail("unproven read"))
    # This observer doesn't change the writer's contract or undo a sent effect.
    assert result.result == "promoted" and load_checkpoint(checkpoint).last_observed_core_commit == head
    assert result.ordered_delivery == "unverified" and result.ordered_observation is None
    assert [m for m,_,_ in dav.requests] == ["GET","PUT","GET"]


def test_conflict_never_publishes_ordered_history(cycle):
    args, dav, base, _, _, checkpoint = cycle
    def change(path):
        dav.files[path], dav.etags[path] = b"human", '"different"'
    dav.before_put = change
    with pytest.raises(PromotionTransportConflict):
        managed.run_promotion_cycle(**args, ordered_sink=lambda _: pytest.fail("conflicted"))
    assert dav.files[REL] == b"human" and len(dav.puts) == 1 and load_checkpoint(checkpoint).last_observed_core_commit == base


@pytest.mark.parametrize("tag,verified", [('"one,tag"', True), ('"one", "another"', False)])
def test_ordered_status_requires_one_strong_precondition_not_an_etag_list(cycle, tag, verified):
    args, dav, _, _, _, _ = cycle
    dav.etags[REL] = tag
    events = []
    result = managed.run_promotion_cycle(**args, ordered_sink=events.append)
    assert bool(events) is verified and (result.ordered_observation is not None) is verified
    assert [m for m,_,_ in dav.requests] == ["GET","PUT","GET"]
    assert dav.puts[0][2]["If-Match"] == tag  # passive witness did not change the primary request


def test_failed_handoff_or_duplicate_next_cycle_never_replays_a_promotion(cycle):
    args, dav, _, head, after, checkpoint = cycle
    def failed(_):
        raise OSError("private status directory")
    one = managed.run_promotion_cycle(**args, ordered_sink=failed)
    assert one.ordered_delivery == "unavailable" and one.ordered_observation.head_commit == head
    assert load_checkpoint(checkpoint).last_observed_core_commit == head
    two = managed.run_promotion_cycle(**args, ordered_sink=lambda _:pytest.fail("no new receipt"))
    assert two.ordered_observation is None and dav.files[REL] == after
    assert [m for m,_,_ in dav.requests] == ["GET","PUT","GET","GET"]


@pytest.mark.parametrize("broken", [
    "digest", "outcome_path", "policy", "checkpoint", "wrong_return_path", "damaged_receipt",
    "symlink_receipt", "hardlinked_plan",
])
def test_evidence_mismatching_primary_transaction_is_not_published(cycle, monkeypatch, broken):
    args, dav, _, _, _, _ = cycle
    execute = managed.execute_managed_promotion
    def wrong(**opts):
        digest, path, receipt, cp = execute(**opts)
        if broken == "digest":
            digest = "0"*64
        elif broken == "checkpoint":
            cp = replace(cp, policy_sha256="f"*64)
        elif broken == "wrong_return_path":
            path = opts["receipt_directory"] / "different-receipt"
        elif broken == "damaged_receipt":
            path.write_bytes(receipt.to_json_bytes() + b"\n")
        elif broken == "symlink_receipt":
            other = path.with_name("moved-fixture")
            path.rename(other)
            path.symlink_to(other)
        elif broken == "hardlinked_plan":
            plan_path = args["state_root"] / "plans" / (receipt.plan_sha256 + ".promotion-plan.json")
            os.link(plan_path, plan_path.with_name("fixture-link"))
        else:
            receipt = (replace(receipt, outcomes=(replace(receipt.outcomes[0], path="another-path"),)) if broken == "outcome_path"
                       else replace(receipt, policy_sha256="9"*64))
            from hashlib import sha256
            digest = sha256(receipt.to_json_bytes()).hexdigest()  # hash consistency is not source/plan identity
        return digest, path, receipt, cp
    monkeypatch.setattr(managed, "execute_managed_promotion", wrong)
    result = managed.run_promotion_cycle(**args, ordered_sink=lambda _:pytest.fail("wrong primary evidence"))
    assert result.ordered_observation is None and result.ordered_delivery == "unverified" and len(dav.puts) == 1


def test_managed_appearance_observation_is_semantic_and_sends_no_extra_get(tmp_path):
    repo, config, plan, checkpoint, receipts = _fixture(tmp_path)
    files = _base_remote(repo, plan)
    files[APPEARANCE_PATH] = _appearance(["private", "obsidian-core"], extra="keep")
    dav = FakeDAV(files, reserialize_appearance=True)
    calls = Counter()
    def wire(**opts):
        calls[opts["method"]] += 1
        r = dav(**opts)
        return replace(r, complete_get=True) if opts["method"] == "GET" and r.status == 200 else r
    witness = OrderedWitness(plan, "https://nextcloud.example/vault", "promoter", wire)
    digest, _, receipt, cp = _execute(repo, config, plan, checkpoint, receipts, witness)
    event = witness.finish(receipt, digest, cp)
    assert event.applied == len(plan.changes) == len(dav.mutations)
    assert calls == {"GET":2*len(plan.changes),"PUT":len(plan.changes)}
    assert json.loads(dav.files[APPEARANCE_PATH])["extra"] == "keep"
