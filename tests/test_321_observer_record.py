"""V2 observer preflight binds rejection evidence to the durable job generation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from contextlib import closing
from hashlib import sha256

from obsidian_automation.artifact_lifecycle import _canonical_json_bytes
from obsidian_automation import pre_review_job as jobs
from obsidian_automation import rejection_observer_record as record
from obsidian_automation.validation_rejection_cleanup import (
    RejectionCleanupError, RejectionCleanupPending, prepare_rejection_cleanup,
)

from test_validation_rejection_cleanup_attestation import CASE, JOB, _state


def test_preflight_binds_all_producer_identities_and_exact_phase_a_stages(
    tmp_path: Path,
) -> None:
    root, proposal = _state(tmp_path)
    proof = record.prepare_observer_preflight(
        root, job_id=JOB, generation_id=CASE,
    )
    assert proof.job_id == JOB
    assert proof.generation_id == CASE
    assert proof.attestation.job_id == JOB
    assert tuple(target.stage for target in proof.attestation.targets) == (
        "input", "context", "generation", "validation",
    )
    with closing(jobs._connect_ro(root)) as conn:
        job = conn.execute("SELECT context_sha256,recipe_sha256 FROM jobs WHERE job_id=?", (JOB,)).fetchone()
        generation = conn.execute("SELECT output_json FROM stage_outputs WHERE generation_id=? AND stage='generation'",
                                  (CASE,)).fetchone()
        assert (proof.context_sha256, proof.recipe_sha256) == tuple(job)
        assert proof.generation_sha256 == json.loads(generation[0])["generation_sha256"]
        assert proof.selection_sha256 == jobs.first_planner_selection(conn, CASE)
    original = prepare_rejection_cleanup(root, CASE)
    assert proof.attestation == original and proof.attestation.proposal_sha256 == proposal
    assert proof.sha256 == sha256(proof.to_json_bytes()).hexdigest()
    assert record.parse_observer_preflight(
        proof.to_json_bytes(), job_id=JOB, generation_id=CASE,
    ) == proof


def test_preflight_bytes_are_flat_canonical_v2_with_bounded_strict_schema(
    tmp_path: Path,
) -> None:
    root, _ = _state(tmp_path)
    proof = record.prepare_observer_preflight(root, job_id=JOB, generation_id=CASE)
    raw = proof.to_json_bytes()
    assert len(raw) <= 16 * 1024
    data = json.loads(raw)
    assert set(data) == {
        "record_version", "kind", "job_id", "generation_id",
        "recipe_sha256", "context_sha256", "selection_sha256",
        "generation_sha256", "proposal_sha256", "validation_sha256",
        "targets",
    }
    assert data["record_version"] == 2
    assert data["kind"] == "observer_rejection_preflight"
    assert raw == _canonical_json_bytes(data)
    for bad in (
        raw + b" ",
        raw + b"{}",
        b" " + raw,
        b"x" * (16 * 1024 + 1),
        proof.attestation.to_json_bytes(),  # v1 is not v2
        raw.replace(b'"record_version":2', b'"record_version":2,"record_version":2'),
    ):
        with pytest.raises(RejectionCleanupError):
            record.parse_observer_preflight(
                bad, job_id=JOB, generation_id=CASE,
            )
    data["unexpected"] = True
    with pytest.raises(RejectionCleanupError):
        record.parse_observer_preflight(
            _canonical_json_bytes(data), job_id=JOB, generation_id=CASE,
        )


def test_copied_proof_cannot_be_replayed_under_another_job_or_generation(
    tmp_path: Path,
) -> None:
    root, _ = _state(tmp_path)
    proof = record.prepare_observer_preflight(root, job_id=JOB, generation_id=CASE)
    raw = proof.to_json_bytes()
    for job_id, generation_id in (("c" * 64, CASE), (JOB, "e" * 64)):
        with pytest.raises(RejectionCleanupError, match="job/generation mismatch"):
            record.parse_observer_preflight(
                raw, job_id=job_id, generation_id=generation_id,
            )


@pytest.mark.parametrize("field", (
    "recipe_sha256", "context_sha256", "selection_sha256",
    "generation_sha256", "proposal_sha256", "validation_sha256",
))
def test_malformed_source_hash_rejected(
    tmp_path: Path, field: str,
) -> None:
    root, _ = _state(tmp_path)
    proof = record.prepare_observer_preflight(root, job_id=JOB, generation_id=CASE)
    data = json.loads(proof.to_json_bytes())
    data[field] = "g" * 64
    with pytest.raises(RejectionCleanupError):
        record.parse_observer_preflight(
            _canonical_json_bytes(data), job_id=JOB, generation_id=CASE,
        )


@pytest.mark.parametrize("change", ["path", "order", "missing"])
def test_exact_original_targets_required(tmp_path, change):
    root, _ = _state(tmp_path)
    data = json.loads(record.prepare_observer_preflight(root, job_id=JOB, generation_id=CASE).to_json_bytes())
    if change == "path":
        data["targets"][0]["path"] = "11-Knowledge/candidate.md"
    elif change == "order":
        data["targets"].reverse()
    else:
        data["targets"].pop()
    with pytest.raises(RejectionCleanupError):
        record.parse_observer_preflight(_canonical_json_bytes(data), job_id=JOB, generation_id=CASE)


def test_current_preflight_rejects_regenerated_generation_but_history_is_not_currentness(
    tmp_path: Path,
) -> None:
    root, _ = _state(tmp_path)
    historical = record.prepare_observer_preflight(
        root, job_id=JOB, generation_id=CASE,
    )
    historical_bytes = historical.to_json_bytes()
    # Offline parsing validates the original, explicitly expected identity; it
    # does not establish that this generation remains current in the database.
    jobs.regenerate_job(root, JOB)
    assert record.parse_observer_preflight(historical_bytes, job_id=JOB, generation_id=CASE) == historical
    with pytest.raises(RejectionCleanupError, match="no longer current"):
        record.prepare_observer_preflight(
            root, job_id=JOB, generation_id=CASE,
        )


@pytest.mark.parametrize("missing", ["publication", "admission"])
def test_missing_publication_or_unassigned_job_remains_pending(tmp_path: Path, missing) -> None:
    root, _ = _state(tmp_path, skipped_stage="validation" if missing == "publication" else None)
    if missing == "admission":
        # Simulate an old generation with a matching Reader file but no first witness.
        with closing(jobs._connect_rw(root)) as conn:
            conn.execute("DELETE FROM planner_selection_admissions WHERE generation_id=?", (CASE,))
            conn.commit()
    with pytest.raises(RejectionCleanupPending, match="publication|assignment"):
        record.prepare_observer_preflight(root, job_id=JOB, generation_id=CASE)
