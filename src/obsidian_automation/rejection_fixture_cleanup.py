"""Unwired #309 executor for an enrolled, in-memory loopback DAV, never a production endpoint."""
from __future__ import annotations

import socket
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .artifact_lifecycle import _require_sha256
from .production_io import canonical_io_lock
from .rejection_check_dav import DAVCheckError
from .rejection_delete_journal import (
    HOLD_REASONS, MAX_ATTEMPTS, DeleteIntent, Progress, load_hold, load_intent, load_progress,
    record_absent, record_hold, record_reply, record_start, save_intent, uncertain,
)
from .rejection_fixture_dav import FixtureEndpoint, RejectionFixtureDAV
from .rejection_generation_guard import generation_guard
from .rejection_observer_current import PreflightKey, RecheckRefused, require_current
from .rejection_observer_handoff import _require_role, read_observer_preflight
from .rejection_publication_fence import publication_gate, require_publication_fence
from .rejection_sync_predelete import _originals
from .validation_rejection_cleanup import STAGES


@dataclass(frozen=True)
class StepResult:
    status: str
    stage: str | None
    # Counts are observations, not a claim that this executor caused every absence.
    absent_after_ack: int
    absent_after_uncertain: int


def _qualify(root, fd, key, channel, roles, phase):
    proof = read_observer_preflight(root, job_id=key.job_id, generation_id=key.generation_id,
                                    expected_sha256=key.sha256, **roles)
    require_publication_fence(fd, proof)
    # Do not take the Sync canonical lock while the Observer needs to take
    # it. The generation guard and the publication gate are already held.
    require_current(channel, key, phase=phase, **roles)
    return proof


def _read(dav, key, stage):
    try:
        return dav.get(generation_id=key.generation_id, stage=stage)
    except DAVCheckError as exc:
        raise RecheckRefused(exc.code, stage) from None


def _match(value, body, tag, stage):
    if value is None:
        raise RecheckRefused("unexpected_absence", stage)
    if value[0] != body:
        raise RecheckRefused("content_changed", stage)
    if value[1] != tag:
        raise RecheckRefused("etag_changed", stage)


@contextmanager
def _preserve_conflicts(fd, intent):
    hold = load_hold(fd, intent)
    if hold is not None:
        stage, reason = hold
        raise RecheckRefused(reason, stage)
    try:
        yield
    except RecheckRefused as exc:
        if exc.code in HOLD_REASONS:
            record_hold(fd, intent, exc.stage, exc.code)
        raise


def prepare_fixture_cleanup(
    ai_root: Path, key: PreflightKey, endpoint: FixtureEndpoint, *, observer_uid: int, sync_uid: int,
    current_channel: socket.socket,
) -> DeleteIntent:
    """Create the immutable first four-tag baseline; no DELETE, never recapture tags on resume."""
    roles = dict(observer_uid=observer_uid, sync_uid=sync_uid)
    _require_role(observer_uid, sync_uid, writer=False)
    dav = RejectionFixtureDAV(endpoint)
    with generation_guard(ai_root, key.job_id, regenerating=False), publication_gate(ai_root) as fd:
        proof = _qualify(ai_root, fd, key, current_channel, roles, "fixture_intent")
        with canonical_io_lock(ai_root):
            originals = _originals(ai_root, proof)
            prior = load_intent(fd, key, endpoint)
            if prior is not None:
                load_progress(fd, prior)  # historical recovery, not a rebaseline
                return prior
            validators = []
            for stage in STAGES:
                value = _read(dav, key, stage)
                if value is None:
                    raise RecheckRefused("unexpected_absence", stage)
                if value[0] != originals[stage]:
                    raise RecheckRefused("content_changed", stage)
                validators.append((stage, value[1]))
            intent = DeleteIntent(key, endpoint, tuple(validators))
            save_intent(fd, intent)
            return intent


def _refusal(status: int) -> str:
    return {412: "if_match_failed", 409: "remote_conflict"}.get(status, f"remote_http_{status}")


def _audit_stage(stage: str, state: Progress, remote, body, tag):
    """Reject contradictions before settling a target or permitting another effect."""
    if state.settled is not None:
        if remote is not None:
            raise RecheckRefused("target_reappeared", stage)
        return
    if state.replies:
        last = state.replies[-1]
        if isinstance(last, int) and (last not in (200, 204) and not uncertain(last)):
            raise RecheckRefused(_refusal(last), stage)
        if remote is None:
            return
        if last in (200, 204):
            raise RecheckRefused("ack_not_absent", stage)
    _match(remote, body, tag, stage)


def run_fixture_cleanup_step(
    ai_root: Path, key: PreflightKey, endpoint: FixtureEndpoint, *, expected_intent_sha256: str,
    observer_uid: int, sync_uid: int, current_channel: socket.socket,
) -> StepResult:
    """One explicit invocation, at most one DELETE. No automatic loop, rediscovery, or remote retry."""
    roles = dict(observer_uid=observer_uid, sync_uid=sync_uid)
    _require_role(observer_uid, sync_uid, writer=False)
    _require_sha256(expected_intent_sha256, label="enrolled delete intent")
    dav = RejectionFixtureDAV(endpoint)
    with generation_guard(ai_root, key.job_id, regenerating=False), publication_gate(ai_root) as fd:
        proof = _qualify(ai_root, fd, key, current_channel, roles, "fixture_delete_step")
        intent = load_intent(fd, key, endpoint)
        if intent is None or intent.sha256 != expected_intent_sha256:
            raise RecheckRefused("intent_mismatch")
        with canonical_io_lock(ai_root), _preserve_conflicts(fd, intent):
            states = load_progress(fd, intent)
            originals = _originals(ai_root, proof)
            tags = dict(intent.validators)
            # Inspect all targets before starting another effect. A returned
            # 204 or settled receipt is not proof the target remains absent.
            current = next((s for s in STAGES if states[s].settled is None), None)
            pending_absent = False
            for stage in STAGES:
                observed = _read(dav, key, stage)
                _audit_stage(stage, states[stage], observed, originals[stage], tags[stage])
                if stage == current:
                    pending_absent = observed is None
            confirmed = sum(s.settled == "absent_after_ack" for s in states.values())
            ambiguous = sum(s.settled == "absent_after_uncertain" for s in states.values())
            if current is None:
                return StepResult("all_absent_observed", None, confirmed, ambiguous)

            history = states[current].replies
            n = len(history)
            last = history[-1] if history else None
            if n and last is None:
                # A start survived without a reply. We cannot infer whether
                # the request was sent or applied. No second send without GET.
                record_reply(fd, intent, current, n, "unknown")
                last = "unknown"
            if pending_absent:
                assert n  # unexpected absence before a durable start is refused above
                if _read(dav, key, current) is not None:
                    raise RecheckRefused("target_reappeared", current)
                ack = last in (200, 204)
                how = "absent_after_ack" if ack else "absent_after_uncertain"
                record_absent(fd, intent, current, n, how)
                return StepResult(how, current, confirmed + int(ack), ambiguous + int(not ack))
            if n >= MAX_ATTEMPTS:
                raise RecheckRefused("retry_exhausted", current)
            # The set sweep isn't atomic. Check this resource's exact bytes
            # and captured strong validator again; the server must enforce
            # the identical If-Match at its actual comparison/removal.
            try:
                with dav.checked_target(generation_id=key.generation_id, stage=current,
                                        etag=tags[current], original=originals[current]) as send:
                    record_start(fd, intent, current, n + 1)
                    try:
                        status = send()
                    except DAVCheckError:
                        record_reply(fd, intent, current, n + 1, "unknown")
                        raise RecheckRefused("response_unknown", current) from None
            except DAVCheckError as exc:
                # Failure of the read-only handshake occurs *before* record_start.
                raise RecheckRefused(exc.code, current) from None
            record_reply(fd, intent, current, n + 1, status)
            if status not in (200, 204):
                raise RecheckRefused(_refusal(status), current)
            if _read(dav, key, current) is not None:
                raise RecheckRefused("ack_not_absent", current)
            record_absent(fd, intent, current, n + 1, "absent_after_ack")
            return StepResult("absent_after_ack", current, confirmed + 1, ambiguous)
