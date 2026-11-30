"""A historical job's first Selection cannot be reconstructed from a later retry."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from obsidian_automation import ai_input_planner as planner
from obsidian_automation import context_bundle, human_projection as projection, pre_review_job as jobs
from obsidian_automation import validation_rejection_cleanup as cleanup
from obsidian_automation.artifact_lifecycle import (
    ensure_artifact_layout, sha256_bytes, store_untrusted_proposal, store_validation_record,
)
from obsidian_automation.generation_artifact import build_generation_record, store_generation_record
from obsidian_automation.planner_selection_binding import SUFFIX, SubmittedSelectionBinding, parse_binding
from test_ai_input_planner import REVISION, _enable_human_projection, _state


STAMP = "2026-01-02T00:00:00Z"
AT = datetime(2026, 1, 3, tzinfo=timezone.utc)
MODELS = dict(deployed_revision=REVISION, generator_model="local-generator", evaluator_model="local-evaluator")


def _inputs(tmp_path, monkeypatch):
    # Only one note so both genuine Planner selections have identical sources.
    vault = tmp_path / "vault"
    knowledge = vault / "11-Knowledge"
    knowledge.mkdir(parents=True)
    note = knowledge / "Sample.md"
    note.write_text("---\ntype: knowledge-note\nstatus: active\ncategory: summary\n---\n# Local sample\n")
    state = _state(tmp_path)
    ensure_artifact_layout(state)
    _enable_human_projection(state)
    monkeypatch.setattr(context_bundle, "_utc_now", lambda: STAMP)
    catalog = planner.build_catalog(vault)
    pair = []
    cursor = planner.PlannerState(catalog.sha256, 1, 0, 0)
    for _ in range(2):
        sel, after = planner.choose_selection(catalog, cursor, batch_size=1, random_cycles=0)
        digest, path = planner._store_selection(state, sel)
        assert digest == sha256_bytes(path.read_bytes())
        context = planner.build_context_bundle(vault, query=planner._SYNTHESIS_QUERY,
                                               source_paths=[row.path for row in sel.entries])
        ctx_sha, _ = planner.store_context_bundle(state, context)
        pair.append((sel, digest, ctx_sha, cursor))
        cursor = after
    a, b = pair
    assert a[0].entries == b[0].entries and a[1] != b[1] and a[2] == b[2]
    recipe = planner._build_recipe(**MODELS, generator_provider=planner.OPENAI_PROVIDER_NAME,
                                   evaluator_provider=planner.OPENAI_PROVIDER_NAME,
                                   generator_model_revision=None, evaluator_model_revision=None)
    return state, vault, context, recipe, a, b


def _plan(state, vault, *, now=AT):
    return planner.plan_once(state, vault, **MODELS, batch_size=1, random_cycles=0, now=now)


def _reject_and_publish(state, context, recipe, case, selection):
    """Use real private records and terminal SQLite attempts; only Sync results are synthetic."""
    sel, digest, ctx_sha, _ = selection
    gen = jobs.start_attempt(state, case, "generation")
    proposal_sha, _ = store_untrusted_proposal(state, json.dumps({
        "contract_version": 1, "operation": "create_note", "mutation_id": "fixture-309",
        "target": {"path": "11-Knowledge/Candidate.md"}, "content": "# Fixture\n",
    }).encode())
    component = recipe.generator
    record = build_generation_record(
        state, context_sha256=ctx_sha, proposal_sha256=proposal_sha,
        implementation_revision=REVISION, prompt_template_version=component.prompt_template_version,
        prompt_template_sha256=component.prompt_template_sha256, model_provider=component.provider,
        model_identifier=component.model_identifier, model_revision=component.model_revision,
        model_config=component.model_config, generated_at=STAMP,
    )
    generation_sha, _ = store_generation_record(state, record)
    jobs.complete_attempt(state, gen["attempt_id"], outcome="succeeded",
                          output={"proposal_sha256": proposal_sha, "generation_sha256": generation_sha})
    val = jobs.start_attempt(state, case, "validation")
    store_validation_record(state, proposal_sha256=proposal_sha, result="rejected",
                            reason="synthetic deterministic rejection", validated_at=STAMP)
    jobs.complete_attempt(state, val["attempt_id"], outcome="deterministic_reject",
                          reason_code="validation_rejected")
    emitted = [
        projection.emit_input_projection(
            state, case_id=case, selection_sha256=digest, selection_policy=sel.policy,
            objective_policy=sel.objective_policy, epoch=sel.epoch, cycle=sel.cycle,
            selected=[row.payload() for row in sel.entries], created_at=context.created_at,
        ),
        projection.emit_context_projection(state, case_id=case, context_sha256=ctx_sha, context=context),
        projection.emit_generation_projection(state, case_id=case, generation_sha256=generation_sha,
                                              proposal_sha256=proposal_sha),
        projection.emit_validation_projection(state, case_id=case, proposal_sha256=proposal_sha),
    ]
    for request_sha, path in emitted:
        req = projection.parse_request(path.read_bytes())
        projection._store_result(state, projection.ProjectionResult(
            request_sha256=request_sha, target_path=req.target_path, content_sha256=req.content_sha256,
            result="created", completed_at=STAMP,
        ))


def _outcome(state, case):
    try:
        proof = cleanup.prepare_rejection_cleanup(state, case)
    except cleanup.RejectionCleanupPending as exc:
        assert "assignment" in str(exc), str(exc)  # not Pending for missing publication
        return "Pending"
    except cleanup.RejectionCleanupError:
        return "Blocked"
    assert [row.stage for row in proof.targets] == list(cleanup.STAGES)
    return "Attested"


def _evidence_bytes(state):
    return {p.relative_to(state): p.read_bytes()
            for stage in (projection.REQUEST_STAGE, projection.RESULT_STAGE)
            for p in (state / stage).rglob("*.json")}


@pytest.mark.parametrize("published_input", ["A", "B"])
def test_historical_job_cannot_acquire_a_first_assignment_on_replay(tmp_path, monkeypatch, published_input):
    state, vault, ctx, recipe, a, b = _inputs(tmp_path, monkeypatch)
    # Ordinary pre-witness submission: SQLite records the Context and recipe, *not* A.
    old = jobs.submit_job(state, context_sha256=a[2], recipe=recipe)
    assert old["created"]
    case = old["generation_id"]
    _reject_and_publish(state, ctx, recipe, case, a if published_input == "A" else b)
    planner._store_state(state, b[3])  # next plan really selects B, with the same job key
    before = _evidence_bytes(state)
    assert len(before) == 8 and _outcome(state, case) == "Pending"
    binding = state / projection.REQUEST_STAGE / "reader" / (case + SUFFIX)
    assert not binding.exists()
    prior_history = jobs.attempt_history(state, old["job_id"])
    for i in range(2):
        event = _plan(state, vault)
        status = event["status"]
        result = _outcome(state, case)
        print(f"published={published_input} retry={i+1}: planner={status}, "
              f"assignment={int(binding.exists())}, cleanup={result}")
        assert (binding.exists(), result) == (False, "Pending")
        assert status == "existing_job_unassigned" and not event["created"] and not event["projection_emitted"]
        assert event["first_selection_sha256"] is None and event["generation_id"] == case
        if i == 0:
            assert event["proposed_selection_sha256"] == b[1]
        with closing(jobs._connect_ro(state)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM planner_selection_admissions").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert not (state / "02-Orchestration" / "input-planner-cadence.json").exists()
        assert _evidence_bytes(state) == before
        assert jobs.attempt_history(state, old["job_id"]) == prior_history


def test_file_only_assignment_on_actual_old_schema_stays_pending(tmp_path, monkeypatch):
    state, vault, ctx, recipe, a, b = _inputs(tmp_path, monkeypatch)
    old = jobs.submit_job(state, context_sha256=a[2], recipe=recipe)
    case = old["generation_id"]
    _reject_and_publish(state, ctx, recipe, case, b)
    reader_file = state / projection.REQUEST_STAGE / "reader" / (case + SUFFIX)
    reader_file.write_bytes(SubmittedSelectionBinding(case, old["job_id"], a[2], b[1],
                                                       old["recipe_sha256"]).to_json_bytes())
    db = state / jobs.ORCHESTRATION_STAGE / jobs.DB_NAME
    # Reproduce the actual old SQLite schema in the disposable DB.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE planner_selection_admissions")
        conn.commit()
    before = db.read_bytes(), _evidence_bytes(state)
    assert _outcome(state, case) == "Pending"
    assert (db.read_bytes(), _evidence_bytes(state)) == before
    planner._store_state(state, b[3])
    assert _plan(state, vault)["status"] == "existing_job_unassigned"
    assert _outcome(state, case) == "Pending" and _evidence_bytes(state) == before[1]


def test_real_first_admission_qualifies_only_the_original_selection(tmp_path, monkeypatch):
    state, vault, ctx, recipe, a, b = _inputs(tmp_path, monkeypatch)
    new = _plan(state, vault)
    assert new["created"] and new["selection_sha256"] == a[1]
    case = jobs.job_status(state, new["job_id"])["current_generation"]["generation_id"]
    _reject_and_publish(state, ctx, recipe, case, a)
    proof = cleanup.prepare_rejection_cleanup(state, case)
    assert len(proof.targets) == 4
    before = _evidence_bytes(state)
    replay = _plan(state, vault, now=AT + timedelta(days=2))
    assert replay["status"] == "existing_job_other_selection"
    assert (replay["first_selection_sha256"], replay["proposed_selection_sha256"]) == (a[1], b[1])
    assert _evidence_bytes(state) == before
    assert cleanup.prepare_rejection_cleanup(state, case) == proof


@pytest.mark.parametrize("hook", ["_store_state", "_clear_pending"])
def test_interrupted_skip_recovers_exact_candidate_without_effects(tmp_path, monkeypatch, hook):
    state, vault, ctx, recipe, a, b = _inputs(tmp_path, monkeypatch)
    old = jobs.submit_job(state, context_sha256=a[2], recipe=recipe)
    case = old["generation_id"]
    _reject_and_publish(state, ctx, recipe, case, a)
    planner._store_state(state, b[3])
    before = _evidence_bytes(state)
    def stop(*args, **kwargs):
        raise OSError("interrupted skipped candidate")
    with monkeypatch.context() as m:
        m.setattr(planner, hook, stop)
        with pytest.raises(OSError, match="interrupted skipped candidate"):
            _plan(state, vault)
    assert planner._load_pending(state)["phase"] == "existing_job_unassigned"
    result = _plan(state, vault)
    assert result["status"] == "existing_job_unassigned" and result["proposed_selection_sha256"] == b[1]
    assert planner._load_pending(state) is None and _evidence_bytes(state) == before
    assert _outcome(state, case) == "Pending"


@pytest.mark.parametrize("replacement_witness", [None, "other"])
def test_unqualified_replacement_does_not_retire_original_submission(tmp_path, monkeypatch, replacement_witness):
    state, vault, _, _, a, b = _inputs(tmp_path, monkeypatch)
    def stop(*args, **kwargs):
        raise OSError("fixture before Input")
    with monkeypatch.context() as m:
        m.setattr(planner, "emit_input_projection", stop)
        with pytest.raises(OSError, match="fixture before Input"):
            _plan(state, vault)
    original = planner._load_pending(state)
    assert original["phase"] == "submitted" and original["selection_sha256"] == a[1]
    new_models = dict(MODELS, deployed_revision="c" * 40)
    replacement_recipe = planner._build_recipe(**new_models, generator_provider=planner.OPENAI_PROVIDER_NAME,
        evaluator_provider=planner.OPENAI_PROVIDER_NAME, generator_model_revision=None, evaluator_model_revision=None)
    replacement = jobs.submit_job(state, context_sha256=a[2], recipe=replacement_recipe,
                                  selection_sha256=b[1] if replacement_witness else None)
    assert replacement["created"]
    before = _evidence_bytes(state)
    try:
        planner.plan_once(state, vault, **new_models, batch_size=1, random_cycles=0, now=AT)
    except jobs.PreReviewJobError as exc:
        assert "Selection" in str(exc)
    old_state = jobs.job_status(state, original["job_id"])["current_generation"]["state"]
    assert (old_state, planner._load_pending(state)) == ("queued", original)
    assert jobs.job_status(state, replacement["job_id"])["current_generation"]["state"] == "queued"
    assert _evidence_bytes(state) == before


def test_first_db_commit_survives_process_exit_before_reader_binding(tmp_path, monkeypatch):
    state, vault, _, _, a, _ = _inputs(tmp_path, monkeypatch)
    child = """
import os, sys
from datetime import datetime
from pathlib import Path
from obsidian_automation import ai_input_planner as p, context_bundle
context_bundle._utc_now = lambda: '2026-01-02T00:00:00Z'
submit = p.submit_job
def stop(*args, **kwargs):
    result = submit(*args, **kwargs)
    assert result['created'] and result['first_selection_sha256'] == sys.argv[3]
    os._exit(79)
p.submit_job = stop
p.plan_once(Path(sys.argv[1]), Path(sys.argv[2]), deployed_revision='a'*40,
            generator_model='local-generator', evaluator_model='local-evaluator',
            batch_size=1, random_cycles=0, now=datetime.fromisoformat('2026-01-03T00:00:00+00:00'))
"""
    src = Path(planner.__file__).resolve().parents[1]
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-c", child, str(state), str(vault), a[1]],
                          env=env, capture_output=True, timeout=20)
    assert proc.returncode == 79, proc.stderr
    assert planner._load_pending(state)["phase"] == "prepared" and not _evidence_bytes(state)
    with closing(jobs._connect_ro(state)) as conn:
        rows = conn.execute("SELECT generation_id,selection_sha256 FROM planner_selection_admissions").fetchall()
    assert len(rows) == 1 and rows[0][1] == a[1]
    result = _plan(state, vault)
    assert result["status"] == "recovered_pending_submission" and not result["created"]
    assert result["generation_id"] == rows[0][0]
    path = state / projection.REQUEST_STAGE / "reader" / (rows[0][0] + SUFFIX)
    assert parse_binding(path.read_bytes()).selection_sha256 == a[1]
    assert len(_evidence_bytes(state)) == 3  # exactly one binding and two requests


def test_late_projection_activation_cannot_witness_a_disabled_admission(tmp_path, monkeypatch):
    state, vault, ctx, recipe, a, b = _inputs(tmp_path, monkeypatch)
    directory = state / projection.REQUEST_STAGE
    disabled = directory.rename(tmp_path / "disabled-projector")
    initial = _plan(state, vault)
    case = jobs.job_status(state, initial["job_id"])["current_generation"]["generation_id"]
    with closing(jobs._connect_ro(state)) as conn:
        assert jobs.first_planner_selection(conn, case) is None
    disabled.rename(directory)
    _reject_and_publish(state, ctx, recipe, case, a)
    before = _evidence_bytes(state)
    retry = _plan(state, vault, now=AT + timedelta(days=2))
    assert retry["status"] == "existing_job_unassigned" and retry["proposed_selection_sha256"] == b[1]
    assert _outcome(state, case) == "Pending" and _evidence_bytes(state) == before


def test_interrupted_revision_replay_checks_exact_replacement_generation(tmp_path, monkeypatch):
    state, vault, _, _, _, _ = _inputs(tmp_path, monkeypatch)
    def stop(*args, **kwargs):
        raise OSError("fixture interruption")
    with monkeypatch.context() as m:
        m.setattr(planner, "emit_input_projection", stop)
        with pytest.raises(OSError, match="fixture interruption"):
            _plan(state, vault)
    original = planner._load_pending(state)
    def retry(revision):
        return planner.plan_once(state, vault, **dict(MODELS, deployed_revision=revision * 40),
                                 batch_size=1, random_cycles=0, now=AT)
    with monkeypatch.context() as m:
        m.setattr(planner, "_store_pending", stop)
        with pytest.raises(OSError, match="fixture interruption"):
            retry("c")
    assert planner._load_pending(state) == original
    def snapshot():
        with closing(jobs._connect_ro(state)) as conn:
            return {table: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {table}"))
                    for table in ("jobs", "generations", "planner_selection_admissions",
                                  "supersessions", "planner_revision_replacements")}
    registered = snapshot()
    assert len(registered["jobs"]) == len(registered["planner_selection_admissions"]) == 2
    ((old, replacement),) = registered["planner_revision_replacements"]
    assert old == original["generation_id"]
    with pytest.raises(jobs.PreReviewJobError, match="not the recorded generation"):
        retry("d")
    assert snapshot() == registered and planner._load_pending(state) == original
    result = retry("c")
    assert result["status"] == "recovered_revision_submission" and result["generation_id"] == replacement
    assert snapshot() == registered and planner._load_pending(state) is None
