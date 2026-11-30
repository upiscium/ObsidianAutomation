"""Historical proof about the ordered changes of one Core plan, not a current Live verdict."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import re


def _hex(value, length):
    return type(value) is str and len(value) == length and re.fullmatch(r"[0-9a-f]+", value) is not None


def audit_scope(target_binding: str, policy_sha256: str) -> str:
    if not _hex(target_binding, 64) or not _hex(policy_sha256, 64):
        raise ValueError("invalid_observation_scope")
    return sha256(b"core-status/v1\0" + bytes.fromhex(target_binding + policy_sha256)).hexdigest()


@dataclass(frozen=True, slots=True)
class CoreOrderedObservation:
    verified_at: datetime
    base_commit: str
    head_commit: str
    scope_sha256: str = field(repr=False)
    receipt_sha256: str = field(repr=False)
    applied: int
    recovered: int
    already_applied: int


CONFLICT_REASON = "conditional_put_412_readback_mismatch"


@dataclass(frozen=True, slots=True)
class CoreConflictObservation:
    observed_at: datetime
    base_commit: str
    head_commit: str
    scope_sha256: str = field(repr=False)
    plan_sha256: str = field(repr=False)
    reason: str = CONFLICT_REASON


def project_conflict(e: object, *, now: datetime) -> dict | None:
    if (type(e) is not CoreConflictObservation or type(now) is not datetime or now.tzinfo is not timezone.utc
            or type(e.observed_at) is not datetime or e.observed_at.tzinfo is not timezone.utc
            or e.observed_at > now or not _hex(e.base_commit, 40) or not _hex(e.head_commit, 40)
            or e.base_commit == e.head_commit or not _hex(e.scope_sha256, 64)
            or not _hex(e.plan_sha256, 64) or type(e.reason) is not str or e.reason != CONFLICT_REASON):
        return None
    return dict(scope="ordered_core_changes", result="conflict", reason=CONFLICT_REASON,
                observed_at=e.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                base_commit=e.base_commit, head_commit=e.head_commit)


def project_ordered(e: object, *, now: datetime) -> dict | None:
    if (type(e) is not CoreOrderedObservation or type(now) is not datetime or now.tzinfo is not timezone.utc
            or type(e.verified_at) is not datetime or e.verified_at.tzinfo is not timezone.utc or e.verified_at > now
            or not _hex(e.base_commit, 40) or not _hex(e.head_commit, 40) or e.base_commit == e.head_commit
            or not _hex(e.scope_sha256, 64) or not _hex(e.receipt_sha256, 64)):
        return None
    counts = (e.applied, e.recovered, e.already_applied)
    if any(type(n) is not int or n < 0 for n in counts) or not 1 <= sum(counts) <= 4096:
        return None  # advancing an empty plan is not verified remote state
    return dict(scope="ordered_core_changes", verified_at=e.verified_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
                base_commit=e.base_commit, head_commit=e.head_commit,
                result="verified_after_dispatch" if e.applied or e.recovered else "verified_noop",
                applied=e.applied, recovered=e.recovered, already_applied=e.already_applied)
