"""#317 redacted read model. No filesystem, systemd, transport or repair API."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re

from .core_ordered_observation import project_conflict, project_ordered

STALE_AFTER_SECONDS = 15 * 60
# The owner's #317 decision covers the exact content-addressed #125 audit,
# NOT future observations of the same three filenames or the same revision.
_ACKNOWLEDGED = (
    "b71879e5bd0ceba6b01ff5059ce54a54d5cbeb4c",
    "547065a80f5ce9de5db10bb09e83daaa9a2a80974725f8e04edab7dbf8516ff5",
)


@dataclass(frozen=True, slots=True)
class CoreAuditObservation:
    """Server-internal observation by a trusted audit producer, not browser input."""
    observed_at: datetime  # UTC time at START of the reads, not render time
    core_commit: str
    plan_sha256: str = field(repr=False)
    audited_files: int
    drift_count: int
    scope_sha256: str | None = field(default=None, repr=False)  # absent in historical v1 handoffs


POLICY_MISMATCH_REASON = "checkpoint_policy_sha256_mismatch"


@dataclass(frozen=True, slots=True)
class CorePolicyMismatch:
    """The local promoter refused admission, before Live I/O. Not a Live audit or effect."""
    observed_at: datetime
    checkpoint_commit: str
    source_commit: str


def project_policy_mismatch(e: object, *, now: datetime) -> dict | None:
    if (type(e) is not CorePolicyMismatch or type(e.observed_at) is not datetime
            or e.observed_at.tzinfo is not timezone.utc or type(now) is not datetime
            or now.tzinfo is not timezone.utc or e.observed_at > now
            or not all(type(sha) is str and re.fullmatch(r"[0-9a-f]{40}", sha)
                       for sha in (e.checkpoint_commit, e.source_commit))):
        return None
    return {
        "scope": "local_core_policy_check", "result": "stopped_before_live_io", "reason": POLICY_MISMATCH_REASON,
        "checkpoint_commit": e.checkpoint_commit, "source_commit": e.source_commit,
        "observed_at": e.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "freshness": "fresh" if (now - e.observed_at).total_seconds() < STALE_AFTER_SECONDS else "stale",
    }


@dataclass(frozen=True, slots=True)
class CoreCheckpointHistory:
    """Checkpoint vs fetched source when checked, not a receipt, retry, or current Live verdict."""
    observed_at: datetime
    checkpoint_commit: str
    source_commit: str
    relation: str


def project_checkpoint_history(e: object, *, now: datetime) -> dict | None:
    if (type(e) is not CoreCheckpointHistory or type(e.observed_at) is not datetime
            or e.observed_at.tzinfo is not timezone.utc or type(now) is not datetime
            or now.tzinfo is not timezone.utc or e.observed_at > now
            or not all(type(s) is str and re.fullmatch(r"[0-9a-f]{40}", s)
                       for s in (e.checkpoint_commit, e.source_commit))
            or type(e.relation) is not str or e.relation not in (
                "same_revision", "pending_descendant", "base_not_in_fetched_history", "unverified")
            or (e.relation == "same_revision") != (e.checkpoint_commit == e.source_commit)):
        return None
    return {
        "scope": "local_core_history_check", "relation": e.relation,
        "checkpoint_commit": e.checkpoint_commit, "source_commit": e.source_commit,
        "observed_at": e.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "freshness": "fresh" if (now - e.observed_at).total_seconds() < STALE_AFTER_SECONDS else "stale",
    }


def project_core_audit(evidence: object, *, now: datetime | None = None, ordered: object = None,
                       conflict: object = None, policy_mismatch: object = None, checkpoint_history: object = None) -> dict:
    """A recent read comparison is neither a write receipt nor a current tree snapshot."""
    current = datetime.now(timezone.utc) if now is None else now
    result = {
        "scope": "core_tracked_managed_paths", "freshness": "unavailable", "result": "unknown",
        "observed_at": None, "observed_core_commit": None, "audited_files": None, "drift_count": None,
        "last_verified_promotion": None, "up_to_date": None,
        "last_promotion_conflict": None,
        # A local gate, not a remote target observation. It does not borrow
        # an audit's freshness or disappear just because an audit is unavailable.
        "last_policy_mismatch": project_policy_mismatch(policy_mismatch, now=current),
        "last_checkpoint_check": project_checkpoint_history(checkpoint_history, now=current),
    }
    if evidence is None:
        return result
    if (type(evidence) is not CoreAuditObservation
            or type(evidence.observed_at) is not datetime or evidence.observed_at.tzinfo is not timezone.utc
            or type(current) is not datetime or current.tzinfo is not timezone.utc
            or type(evidence.core_commit) is not str or not re.fullmatch(r"[0-9a-f]{40}", evidence.core_commit)
            or type(evidence.plan_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", evidence.plan_sha256)
            or (evidence.scope_sha256 is not None and (type(evidence.scope_sha256) is not str
                                                       or not re.fullmatch(r"[0-9a-f]{64}", evidence.scope_sha256)))
            or type(evidence.audited_files) is not int or not 1 <= evidence.audited_files <= 4096
            or type(evidence.drift_count) is not int or not 0 <= evidence.drift_count <= evidence.audited_files):
        return {**result, "freshness": "invalid"}
    age = (current - evidence.observed_at).total_seconds()
    if age < 0 or (evidence.plan_sha256 == _ACKNOWLEDGED[1]
                   and (evidence.core_commit, evidence.audited_files, evidence.drift_count)
                   != (_ACKNOWLEDGED[0], 329, 3)):
        return {**result, "freshness": "invalid"}
    result["observed_at"] = evidence.observed_at.isoformat(timespec="seconds").replace("+00:00", "Z")
    if age >= STALE_AFTER_SECONDS:
        return {**result, "freshness": "stale"}
    # An attempted promotion does not advance the checkpoint, so its last
    # scoped audit may precede the conflict. This is not a new Live verdict.
    incident = project_conflict(conflict, now=current)
    if incident is not None and evidence.scope_sha256 == conflict.scope_sha256:
        result["last_promotion_conflict"] = incident
    state = "matched_when_read"
    if evidence.drift_count:
        state = ("intentional_drift" if (evidence.core_commit, evidence.plan_sha256) == _ACKNOWLEDGED
                  else "live_drift")
    # The service's previous scope or private historical receipts cannot label a
    # new target. Even a matching ordered history never turns an audit into "up to date".
    last = project_ordered(ordered, now=evidence.observed_at)
    if last is not None and evidence.scope_sha256 == ordered.scope_sha256:
        result["last_verified_promotion"] = last
    return {**result, "freshness": "fresh", "result": state, "observed_core_commit": evidence.core_commit,
            "audited_files": evidence.audited_files, "drift_count": evidence.drift_count}
