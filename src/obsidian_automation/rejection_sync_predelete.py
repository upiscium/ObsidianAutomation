"""Unwired, synthetic-DAV-only Sync pre-delete *check*. No DELETE, retry, intent or tombstone."""
from __future__ import annotations

import socket
from dataclasses import dataclass
from pathlib import Path

from .artifact_lifecycle import ArtifactLifecycleError, sha256_bytes
from .human_projection import _request_role_dir, _result_dir, parse_request, parse_result
from .rejection_check_dav import DAVCheckError, LoopbackRecheckDAV, is_strong_tag
from .rejection_observer_current import PreflightKey, RecheckRefused, require_current
from .rejection_observer_handoff import read_observer_preflight
from .rejection_observer_record import ObserverPreflight
from .validation_rejection_cleanup import MAX_REQUEST_BYTES, MAX_RESULT_BYTES, ROLES, STAGES, _bounded_regular_file


@dataclass(frozen=True)
class HandoffObservation:
    """Private to the trusted Sync invocation; no durable encoding or external input contract."""
    key: PreflightKey
    fixture_port: int
    validators: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ReadOnlyMatch:
    key: PreflightKey
    stages: tuple[str, ...]

    @property
    def status(self) -> str:
        return "matched_read_only"

    @property
    def delete_authorized(self) -> bool:
        return False


def _originals(root: Path, proof: ObserverPreflight) -> dict[str, bytes]:
    """Sync reads only four named publication requests/results, not the scheduler or private producers."""
    originals = {}
    try:
        results = _result_dir(root)
        for target in proof.attestation.targets:
            requests = _request_role_dir(root, ROLES[target.stage])
            raw = _bounded_regular_file(requests / f"{target.request_sha256}.projection.json", cap=MAX_REQUEST_BYTES)
            receipt = _bounded_regular_file(results / f"{target.request_sha256}.projection-result.json",
                                            cap=MAX_RESULT_BYTES)
            if sha256_bytes(raw) != target.request_sha256 or sha256_bytes(receipt) != target.result_sha256:
                raise RecheckRefused("publication_mismatch", target.stage)
            req, result = parse_request(raw), parse_result(receipt)
            if (req.to_json_bytes() != raw or result.to_json_bytes() != receipt
                    or req.case_id != proof.generation_id or req.stage != target.stage
                    or req.target_path != target.path or result.target_path != target.path
                    or req.content_sha256 != target.content_sha256 or result.content_sha256 != target.content_sha256
                    or result.request_sha256 != target.request_sha256 or result.result not in {"created", "already_matching"}):
                raise RecheckRefused("publication_mismatch", target.stage)
            originals[target.stage] = req.content.encode("utf-8")
    except RecheckRefused:
        raise
    except (ArtifactLifecycleError, OSError, ValueError, RecursionError):
        raise RecheckRefused("publication_unverified") from None
    return originals


def _observe_set(
    ai_root: Path, key: PreflightKey, *, observer_uid: int, sync_uid: int, current_channel: socket.socket,
    fixture_port: int, pinned: dict[str, str] | None,
) -> tuple[tuple[str, str], ...]:
    roles = {"observer_uid": observer_uid, "sync_uid": sync_uid}
    try:
        proof = read_observer_preflight(ai_root, job_id=key.job_id, generation_id=key.generation_id,
                                        expected_sha256=key.sha256, **roles)
    except ArtifactLifecycleError:
        raise RecheckRefused("handoff_unverified") from None
    phase = "capture" if pinned is None else "check"
    require_current(current_channel, key, phase=phase + "_begin", **roles)
    originals = _originals(ai_root, proof)
    dav = LoopbackRecheckDAV(fixture_port)
    observed = []
    for target in proof.attestation.targets:
        stage = target.stage
        try:
            body, tag = dav.get(generation_id=key.generation_id, stage=stage,
                                if_match=None if pinned is None else pinned[stage])
        except DAVCheckError as exc:
            raise RecheckRefused(exc.code, stage) from None
        if body != originals[stage]:
            raise RecheckRefused("content_changed", stage)
        observed.append((stage, tag))
    require_current(current_channel, key, phase=phase + "_end", **roles)
    return tuple(observed)


def observe_at_handoff(
    ai_root: Path, key: PreflightKey, *, observer_uid: int, sync_uid: int,
    current_channel: socket.socket, fixture_port: int,
) -> HandoffObservation:
    """v2 has no publication-time ETags. Pin four strong tags only on matching original bytes."""
    validators = _observe_set(ai_root, key, observer_uid=observer_uid, sync_uid=sync_uid,
                              current_channel=current_channel, fixture_port=fixture_port, pinned=None)
    return HandoffObservation(key, fixture_port, validators)


def recheck_before_delete(
    ai_root: Path, key: PreflightKey, *, baseline: HandoffObservation, observer_uid: int, sync_uid: int,
    current_channel: socket.socket, fixture_port: int,
) -> ReadOnlyMatch:
    """Recheck all four originals and their saved strong validators. No automatic rebasing or mutation."""
    if (not isinstance(baseline, HandoffObservation) or baseline.key != key or baseline.fixture_port != fixture_port
            or tuple(stage for stage, _ in baseline.validators) != STAGES
            or not all(is_strong_tag(tag) for _, tag in baseline.validators)):
        raise RecheckRefused("handoff_observation_mismatch")
    _observe_set(ai_root, key, observer_uid=observer_uid, sync_uid=sync_uid, current_channel=current_channel,
                 fixture_port=fixture_port, pinned=dict(baseline.validators))
    return ReadOnlyMatch(key, STAGES)
