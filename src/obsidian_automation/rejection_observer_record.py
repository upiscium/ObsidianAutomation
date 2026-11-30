"""Observer preflight v2: exact historical evidence, not a Sync mutation intent."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .artifact_lifecycle import (
    ArtifactLifecycleError, _canonical_json_bytes, _decode_json_object, _require_sha256, sha256_bytes,
)
from .validation_rejection_cleanup import (
    MAX_SCAN, RejectionCleanupAttestation, RejectionCleanupError, _check_rejection, parse_attestation,
)

MAX_PROOF_BYTES = 16 * 1024
_KIND = "observer_rejection_preflight"


@dataclass(frozen=True)
class ObserverPreflight:
    attestation: RejectionCleanupAttestation
    context_sha256: str
    recipe_sha256: str
    selection_sha256: str
    generation_sha256: str

    @property
    def job_id(self) -> str:
        return self.attestation.job_id

    @property
    def generation_id(self) -> str:
        return self.attestation.case_id

    def to_json_bytes(self) -> bytes:
        return _canonical_json_bytes({
            "record_version": 2, "kind": _KIND,
            "job_id": self.job_id, "generation_id": self.generation_id,
            "context_sha256": self.context_sha256, "recipe_sha256": self.recipe_sha256,
            "selection_sha256": self.selection_sha256, "generation_sha256": self.generation_sha256,
            "proposal_sha256": self.attestation.proposal_sha256,
            "validation_sha256": self.attestation.validation_sha256,
            "targets": [t.payload() for t in self.attestation.targets],
        })

    @property
    def sha256(self) -> str:
        return sha256_bytes(self.to_json_bytes())


def parse_observer_preflight(data: bytes, *, job_id: str, generation_id: str) -> ObserverPreflight:
    """Verify canonical bytes against the caller's job AND generation, not file-derived IDs."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_PROOF_BYTES:
        raise RejectionCleanupError("observer preflight exceeds size contract")
    try:
        v = _decode_json_object(data, label="observer preflight")
        if (set(v) != {"record_version", "kind", "job_id", "generation_id", "context_sha256",
                       "recipe_sha256", "selection_sha256", "generation_sha256", "proposal_sha256",
                       "validation_sha256", "targets"}
                or type(v["record_version"]) is not int or v["record_version"] != 2 or v["kind"] != _KIND):
            raise RejectionCleanupError("observer preflight schema mismatch")
        if (v["job_id"] != _require_sha256(job_id, label="expected job")
                or v["generation_id"] != _require_sha256(generation_id, label="expected generation")):
            raise RejectionCleanupError("observer preflight job/generation mismatch")
        # Reuse Phase A's four fixed, ordered targets; no second path allowlist.
        a = parse_attestation(_canonical_json_bytes({
            "record_version": 1, "kind": "deterministic_validation_reject_preflight",
            "job_id": job_id, "case_id": generation_id, "proposal_sha256": v["proposal_sha256"],
            "validation_sha256": v["validation_sha256"], "targets": v["targets"],
        }))
        record = ObserverPreflight(
            a, _require_sha256(v["context_sha256"], label="Context digest"),
            _require_sha256(v["recipe_sha256"], label="recipe digest"),
            _require_sha256(v["selection_sha256"], label="Selection digest"),
            _require_sha256(v["generation_sha256"], label="Generation artifact digest"),
        )
        if record.to_json_bytes() != data:
            raise RejectionCleanupError("observer preflight is not canonical")
        return record
    except RejectionCleanupError:
        raise
    except (ArtifactLifecycleError, ValueError, TypeError, RecursionError):
        raise RejectionCleanupError("invalid observer preflight") from None


def prepare_observer_preflight(
    ai_root: Path, *, job_id: str, generation_id: str, max_scan: int = MAX_SCAN,
) -> ObserverPreflight:
    _require_sha256(job_id, label="expected job")
    checked = _check_rejection(ai_root, generation_id, max_scan=max_scan)
    assignment = checked.assignment
    record = ObserverPreflight(checked.attestation, assignment.context_sha256, assignment.recipe_sha256,
                               assignment.selection_sha256, checked.generation_sha256)
    return parse_observer_preflight(record.to_json_bytes(), job_id=job_id, generation_id=generation_id)
