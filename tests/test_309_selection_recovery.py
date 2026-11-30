"""Legacy Planner replay must observe its original Selection, not mint it."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import obsidian_automation.ai_input_planner as planner
from obsidian_automation.ai_input_planner import AIInputPlannerError
from obsidian_automation.human_projection import parse_request
from obsidian_automation.planner_selection_binding import SUFFIX
from test_ai_input_planner import REVISION, _enable_human_projection, _jobs, _state, _vault


def _run(state: Path, vault: Path, *, revision=REVISION, random_cycles=0):
    return planner.plan_once(
        state,
        vault,
        deployed_revision=revision,
        generator_model="gemma4:12b",
        evaluator_model="gemma4:12b",
        batch_size=2,
        target_inflight=1,
        coverage_cycles=1,
        random_cycles=random_cycles,
    )


def _snapshot(state: Path) -> dict:
    root = state / "02-Orchestration"
    pending = root / "input-planner-pending.json"
    cadence = root / "input-planner-cadence.json"
    planner_state = root / "input-planner-state.json"
    return {
        "pending": pending.read_bytes(),
        "cadence": cadence.read_bytes() if cadence.exists() else None,
        "state": planner_state.read_bytes() if planner_state.exists() else None,
        "jobs": ([tuple(row) for row in _jobs(state)]
                 if (root / "pre-review-jobs.sqlite3").exists() else None),
        "projection": {
            str(path.relative_to(state)): path.read_bytes()
            for path in sorted((state / "16-Human-Projection").rglob("*.projection.json"))
        },
        "binding": {
            str(path.relative_to(state)): path.read_bytes()
            for path in sorted((state / "16-Human-Projection" / "reader").glob(f"*{SUFFIX}"))
        },
    }


def _interrupt(monkeypatch, tmp_path, hook_name, *, seed_state=None, random_cycles=0):
    vault, state = _vault(tmp_path), _state(tmp_path)
    _enable_human_projection(state)
    if seed_state:
        planner._store_state(state, seed_state(planner.build_catalog(vault)))
    def stop(*args, **kwargs):
        raise OSError("isolated planner interruption")
    with monkeypatch.context() as m:
        m.setattr(planner, hook_name, stop)
        with pytest.raises(OSError, match="isolated planner interruption"):
            _run(state, vault, random_cycles=random_cycles)
    pending_path = state / "02-Orchestration" / planner.PENDING_FILE
    pending = json.loads(pending_path.read_bytes())
    selection = pending_path.parent / planner.SELECTION_DIR / f"{pending['selection_sha256']}.selection.json"
    assert selection.is_file()
    return state, vault, pending_path, pending, selection


@pytest.mark.parametrize(("hook", "expected_status"), [
    ("submit_job", "recovered_pending_submission"),
    ("emit_submitted_selection_binding", "recovered_pending_submission"),
    ("_clear_pending", "recovered_committed_submission"),
])
def test_missing_selection_stops_without_side_effects_then_recovers(monkeypatch, tmp_path, hook, expected_status):
    state, vault, journal, pending, selection = _interrupt(monkeypatch, tmp_path, hook)
    saved = selection.rename(tmp_path / "original.selection.json")
    before = _snapshot(state)
    with pytest.raises(AIInputPlannerError, match="Selection"):
        _run(state, vault)
    assert _snapshot(state) == before
    assert not selection.exists()

    saved.rename(selection)
    recovered = _run(state, vault)
    assert recovered["status"] == expected_status and not journal.exists()
    assert recovered["selection_sha256"] == pending["selection_sha256"] == planner.sha256_bytes(selection.read_bytes())
    jobs = _jobs(state)
    assert len(jobs) == 1
    reader = state / "16-Human-Projection" / "reader"
    assert [p.name for p in reader.glob(f"*{SUFFIX}")] == [jobs[0]["generation_id"] + SUFFIX]
    requests = [
        parse_request(path.read_bytes()) for path in reader.glob("*.projection.json")
    ]
    assert sorted(item.stage for item in requests) == ["context", "input"]
    assert {item.case_id for item in requests} == {jobs[0]["generation_id"]}
    assert next(item.source_sha256 for item in requests if item.stage == "input") == pending["selection_sha256"]


@pytest.mark.parametrize("change", ["order", "policy", "cycle", "alternate", "bytes"])
def test_bad_selection_cannot_supersede_an_existing_job(monkeypatch, tmp_path, change):
    state, vault, journal, pending, selection = _interrupt(monkeypatch, tmp_path, "emit_input_projection")
    if change == "order":
        pending["selected"].reverse()
    elif change == "policy":
        pending["selection_policy"] = planner.RANDOM_POLICY
    elif change == "cycle":
        pending["cycle"] += 1
    elif change == "alternate":
        # A genuine second coverage Selection with identical source rows but
        # a different cycle. Its own hash is valid; it is not this plan.
        catalog = planner.build_catalog(vault)
        prior = planner.PlannerState(catalog.sha256, 1, 0, 0)
        later, _ = planner.choose_selection(catalog, replace(prior, cycle=1), batch_size=2, random_cycles=0)
        digest, _ = planner._store_selection(state, later)
        assert [row.payload() for row in later.entries] == pending["selected"]
        assert digest != pending["selection_sha256"]
        pending["selection_sha256"] = digest
    else:
        selection.write_bytes(selection.read_bytes() + b" ")
    journal.write_bytes(planner._pending_bytes(pending))
    before = _snapshot(state)
    with pytest.raises(AIInputPlannerError, match="Selection"):
        _run(state, vault, revision="c" * 40)
    assert _snapshot(state) == before
    assert len(before["jobs"]) == 1 and before["jobs"][0][-1] == "queued"


@pytest.mark.parametrize(("cycle", "cursor", "random_cycles", "policy", "epoch"), [
    (1, 0, 1, planner.RANDOM_POLICY, 1),       # random interleave
    (4, 2, 0, planner.COVERAGE_POLICY, 2),     # completed catalog, next epoch
])
def test_original_noninitial_selection_can_resume(monkeypatch, tmp_path, cycle, cursor, random_cycles, policy, epoch):
    state, vault, journal, pending, _ = _interrupt(
        monkeypatch, tmp_path, "submit_job", random_cycles=random_cycles,
        seed_state=lambda cat: planner.PlannerState(cat.sha256, 1, cursor, cycle),
    )
    assert (pending["selection_policy"], pending["epoch"]) == (policy, epoch)
    result = _run(state, vault, random_cycles=random_cycles)
    assert result["selection_sha256"] == pending["selection_sha256"]
    assert not journal.exists() and len(_jobs(state)) == 1


@pytest.mark.parametrize("hook", ["emit_input_projection", "_clear_pending"])
def test_coherent_alternative_cannot_override_the_recorded_assignment(monkeypatch, tmp_path, hook):
    state, vault, journal, pending, _ = _interrupt(
        monkeypatch, tmp_path, hook, seed_state=lambda cat: planner.PlannerState(cat.sha256, 1, 0, 1),
    )
    catalog = planner.build_catalog(vault)
    alternate, _ = planner.choose_selection(
        catalog, planner.PlannerState(catalog.sha256, 1, 0, 1), batch_size=2,
        coverage_cycles=1, random_cycles=1,
    )
    digest, _ = planner._store_selection(state, alternate)
    assert alternate.policy == planner.RANDOM_POLICY and digest != pending["selection_sha256"]
    rows = [row.payload() for row in alternate.entries]
    assert {row["path"]: row for row in rows} == {row["path"]: row for row in pending["selected"]}
    pending.update(selection_sha256=digest, selection_policy=alternate.policy, selected=rows)
    journal.write_bytes(planner._pending_bytes(pending))
    before = _snapshot(state)
    assert len(before["binding"]) == 1
    with pytest.raises(AIInputPlannerError, match="Selection"):
        _run(state, vault, revision="c" * 40)
    assert _snapshot(state) == before


def test_committed_cursor_does_not_replace_a_missing_assignment(monkeypatch, tmp_path):
    state, vault, journal, pending, _ = _interrupt(monkeypatch, tmp_path, "_clear_pending")
    binding = state / "16-Human-Projection" / "reader" / (pending["generation_id"] + SUFFIX)
    saved = binding.rename(tmp_path / "original.binding")
    before = _snapshot(state)
    with pytest.raises(AIInputPlannerError, match="Selection"):
        _run(state, vault)
    assert _snapshot(state) == before and not binding.exists()
    saved.rename(binding)
    assert _run(state, vault)["status"] == "recovered_committed_submission"
    assert not journal.exists()
