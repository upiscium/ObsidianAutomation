"""A generic exception, a 412, or a different managed path is not evidence of this incident."""
from dataclasses import replace

import pytest

from obsidian_automation import core_audit_status_file as handoff
from obsidian_automation import managed_promotion_deployment as managed
from obsidian_automation import promotion_deployment as deployment
from obsidian_automation.core_ordered_witness import OrderedWitness
from obsidian_automation.core_promotion_transport import (
    ConditionalPutReadbackConflict, HTTPResponse, PromotionTransportConflict, PromotionTransportNetworkError,
    load_checkpoint,
)
from test_317_core_audit_status import status_dir
from test_317_ordered_witness import REL, cycle
from test_managed_promotion_transport import APPEARANCE_PATH, FakeDAV, _appearance, _base_remote, _execute, _fixture
from test_promotion_deployment import _git


def human_race(dav):
    def change(path):
        dav.files[path], dav.etags[path] = b"other content", '"changed"'
    dav.before_put = change


@pytest.mark.parametrize("case", [
    "preflight", "incomplete_preflight", "incomplete_readback", "missing_readback", "lost_put",
    "lost_get", "original_after_412", "desired_after_412", "non_412", "weak_guard_list",
])
def test_no_incident_for_unwitnessed_or_nonconflicted_put(cycle, case):
    opts, dav, _, _, desired, checkpoint = cycle
    base = checkpoint.read_bytes()
    human_race(dav)
    if case == "preflight":
        dav.files[REL] = b"already changed"
    elif case == "weak_guard_list":
        dav.etags[REL] = '"one","two"'
    elif case in ("original_after_412", "desired_after_412"):
        updated = dav.files[REL] if case == "original_after_412" else desired
        def race(path):
            dav.files[path], dav.etags[path] = updated, '"changed"'
        dav.before_put = race

    def request(**kw):
        r = dav(**kw)
        if kw["method"] == "PUT":
            if case == "non_412":
                return replace(r, status=409)
            if case == "lost_put":
                raise PromotionTransportNetworkError("lost PUT response")
        elif dav.puts:
            if case == "lost_get":
                raise PromotionTransportNetworkError("lost readback")
            if case == "missing_readback":
                return HTTPResponse(404, b"", None)
            if case == "incomplete_readback":
                return replace(r, complete_get=False)
        elif case == "incomplete_preflight":
            return replace(r, complete_get=False)
        return r

    ordered, incidents = [], []
    args = dict(opts, http_transport=request, ordered_sink=ordered.append, conflict_sink=incidents.append)
    if case == "desired_after_412":
        result = managed.run_promotion_cycle(**args)
        assert result.ordered_delivery == "recorded" and len(ordered) == 1 and ordered[0].recovered == 1
    else:
        exc = PromotionTransportNetworkError if case in ("original_after_412", "lost_get") else PromotionTransportConflict
        with pytest.raises(exc):
            managed.run_promotion_cycle(**args)
        assert not ordered and checkpoint.read_bytes() == base
    assert not incidents and len(dav.puts) == (0 if case == "preflight" else 1)


@pytest.mark.parametrize("unbound", ["policy", "head", "checkpoint", "plan", "scope", "wrong_plan", "wrong_target", "wrong_readback"])
def test_412_not_published_if_private_evidence_no_longer_matches(cycle, monkeypatch, unbound):
    opts, dav, base, _, _, checkpoint = cycle
    human_race(dav)
    execute = managed.execute_managed_promotion
    def corrupt(**kw):
        try:
            return execute(**kw)
        except ConditionalPutReadbackConflict as error:
            if unbound == "policy":
                kw["config_path"].write_bytes(kw["config_path"].read_bytes() + b"\n")
            elif unbound == "head":
                _git(kw["core_repository"], "update-ref", "refs/remotes/origin/main", base)
            elif unbound == "checkpoint":
                checkpoint.write_bytes(replace(load_checkpoint(checkpoint), updated_at="2000-01-01T00:00:00Z").to_json_bytes())
            elif unbound == "plan":
                path, = (opts["state_root"] / "plans").glob("*.promotion-plan.json")
                path.write_bytes(path.read_bytes() + b"\n")
            elif unbound == "scope":
                kw["transport"].scope = "a" * 64
            elif unbound == "wrong_plan":
                kw["transport"].plan = replace(kw["plan"], head_commit="f"*40)
            elif unbound == "wrong_target":
                error.change = replace(error.change, path=REL + ".other")
            elif unbound == "wrong_readback":
                error.readback = replace(error.readback, content_sha256="a" * 64)
            raise
    monkeypatch.setattr(managed, "execute_managed_promotion", corrupt)
    events = []
    with pytest.raises(PromotionTransportConflict) as error:
        managed.run_promotion_cycle(**opts, ordered_sink=events.append, conflict_sink=events.append)
    assert error.value.conflict_delivery == "unverified" and not events
    assert len(dav.puts) == 1 and dav.files[REL] == b"other content"
    assert load_checkpoint(checkpoint).last_observed_core_commit == base


@pytest.mark.parametrize("broken", ["missing_guard", "extra_guard", "wrong_body"])
def test_witness_checks_the_actual_conditional_request_and_sent_content(cycle, monkeypatch, broken):
    opts, dav, _, _, _, _ = cycle
    human_race(dav)
    execute = managed.execute_managed_promotion
    def modified(**kw):
        witness = kw["transport"]
        def send(**request):
            if request["method"] == "PUT":
                if broken == "wrong_body":
                    request["body"] = b"not the plan"
                elif broken == "extra_guard":
                    request["headers"] = {**request["headers"], "if-match": "*"}
                else:
                    request["headers"] = {}
            return witness(**request)
        return execute(**dict(kw, transport=send))
    monkeypatch.setattr(managed, "execute_managed_promotion", modified)
    with pytest.raises(ConditionalPutReadbackConflict) as failure:
        managed.run_promotion_cycle(**opts, conflict_sink=lambda _: pytest.fail("invalid guard/body"))
    assert failure.value.conflict_delivery == "unverified" and len(dav.puts) == 1


@pytest.mark.parametrize("after_publish", [False, True])
def test_incident_delivery_failure_propagates_original_conflict_and_never_replays(cycle, status_dir, after_publish):
    opts, dav, _, _, _, checkpoint = cycle
    directory, fd, uid = status_dir
    original = checkpoint.read_bytes()
    human_race(dav)
    calls = []
    def failing_sink(event):
        calls.append(event)
        if after_publish:
            handoff._write_conflict_at(fd, uid, event)
        raise OSError("private handoff error")
    with pytest.raises(ConditionalPutReadbackConflict) as failure:
        managed.run_promotion_cycle(**opts, conflict_sink=failing_sink)
    assert failure.value.conflict_delivery == "unavailable" and len(calls) == 1
    assert len(dav.puts) == 1 and dav.files[REL] == b"other content" and original == checkpoint.read_bytes()
    assert (directory / handoff._CONFLICT_LEAF).exists() is after_publish
    assert not (directory / handoff._ORDERED_LEAF).exists() and not (directory / handoff._LEAF).exists()


def test_other_attempts_do_not_erase_or_retimestamp_a_recorded_conflict(cycle, status_dir):
    opts, dav, base, head, desired, checkpoint = cycle
    directory, fd, uid = status_dir
    def incident(event):
        # Do not publish after releasing the producer lock or reacquire it in another cycle.
        with pytest.raises(deployment.PromotionDeploymentError, match="already_running"):
            with deployment._production_lock(opts["state_root"] / "promotion.lock"):
                pytest.fail("not under the producer lock")
        handoff._write_conflict_at(fd, uid, event)
    sinks = {"conflict_sink": incident, "ordered_sink": lambda e: handoff._write_ordered_at(fd, uid, e)}
    human_race(dav)
    with pytest.raises(ConditionalPutReadbackConflict) as failure:
        managed.run_promotion_cycle(**opts, **sinks)
    assert failure.value.conflict_delivery == "recorded"
    path = directory / handoff._CONFLICT_LEAF
    incident_before = path.stat().st_ino, path.read_bytes()
    # A later explicit invocation stops at preflight. It neither reissues the PUT nor mints a new 412.
    with pytest.raises(PromotionTransportConflict) as failure:
        managed.run_promotion_cycle(**opts, **sinks)
    assert failure.value.conflict_delivery == "unverified" and load_checkpoint(checkpoint).last_observed_core_commit == base
    assert not (directory / handoff._ORDERED_LEAF).exists()
    # After somebody else supplies the exact desired bytes, the new ordered confirmation is a no-op.
    dav.files[REL] = desired
    result = managed.run_promotion_cycle(**opts, **sinks)
    assert result.ordered_delivery == "recorded" and handoff._read_ordered_at(fd, uid).already_applied == 1
    assert load_checkpoint(checkpoint).last_observed_core_commit == head
    assert (path.stat().st_ino, path.read_bytes()) == incident_before and len(dav.puts) == 1


@pytest.mark.parametrize("flags,expected", [([], (False, False, False)),
    (["--core-audit-status"], (True, False, False)), (["--core-audit-status", "--core-ordered-status"], (True, True, True))])
def test_managed_cli_opt_in_is_the_only_source_of_fixed_status_sinks(flags, expected, monkeypatch, capsys):
    seen = []
    def probe(**opts):
        seen.extend(opts[k] is target for k, target in (("audit_sink", handoff.record_last_audit),
                    ("ordered_sink", handoff.record_last_ordered), ("conflict_sink", handoff.record_last_conflict)))
        raise PromotionTransportConflict("private path")
    monkeypatch.setattr(managed, "run_promotion_cycle", probe)
    assert managed.main(flags) == 3 and tuple(seen) == expected
    out = capsys.readouterr()
    assert out.out == "" and "private path" not in out.err


@pytest.mark.parametrize("case", ["managed_mismatch", "managed_match", "later_create_conflict", "later_unrelated_conflict"])
def test_appearance_compared_semantically_and_earlier_412_never_reassigned(tmp_path, case):
    repo, config, plan, checkpoint, receipts = _fixture(tmp_path)
    dav = FakeDAV(_base_remote(repo, plan))
    # Different bytes in all four cases. Only managed state decides whether the refused update was recovered.
    snippets = ["private", "obsidian-core"]
    if case != "managed_mismatch":
        snippets.append("obsidian-core-mobile")
    dav.concurrent_before_mutation[APPEARANCE_PATH] = _appearance(snippets, extra="human")
    created = next(c.path for c in plan.changes if c.action == "create")
    if case.startswith("later_"):
        dav.concurrent_before_mutation[created] = b"different CSS"

    def wire(**kw):
        r = dav(**kw)
        if kw["method"] == "PUT" and kw["target_url"].endswith(created) and case == "later_unrelated_conflict":
            return replace(r, status=409)
        return replace(r, complete_get=True) if kw["method"] == "GET" and r.status == 200 else r

    witness = OrderedWitness(plan, "https://nextcloud.example/vault", "promoter", wire)
    if case == "managed_match":
        digest, _, receipt, cp = _execute(repo, config, plan, checkpoint, receipts, witness)
        assert witness.finish(receipt, digest, cp).recovered == 1
        return
    with pytest.raises(PromotionTransportConflict) as failure:
        _execute(repo, config, plan, checkpoint, receipts, witness)
    incident = witness.conflict(failure.value)
    if case == "later_unrelated_conflict":
        assert incident is None
    else:
        assert incident and (incident.base_commit, incident.head_commit) == (plan.base_commit, plan.head_commit)
        assert failure.value.change.path == (APPEARANCE_PATH if case == "managed_mismatch" else created)
        if case == "later_create_conflict":
            assert dav.mutations[-1][2]["If-None-Match"] == "*"
    assert load_checkpoint(checkpoint).last_observed_core_commit == plan.base_commit
