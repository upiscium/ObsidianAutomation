"""Historical observation of ONE fixed public ref, not the health of GitHub Sync.

The trusted publisher supplies its expected candidate. No producer paths, object
IDs, job payloads or free text cross the Dashboard boundary.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re

VERIFIED = frozenset(("matched", "matched_after_error"))
OUTCOMES = VERIFIED | {"no_change", "ref_mismatch", "unavailable"}
FRESH_FOR = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class RefCheck:
    observed_at: datetime  # UTC at the start of the ref read, not file mtime or page refresh
    candidate: str = field(repr=False)
    outcome: str
    run_key: str | None = field(default=None, repr=False)
    run_effect: str = "unconfirmed"


@dataclass(frozen=True, slots=True)
class PublicationHistory:
    latest: RefCheck
    last_verified: RefCheck | None  # last verified ref MATCH (also available from v1)
    last_advanced: RefCheck | None = None  # same-attempt fast-forward ACK *and* independent exact read


def is_oid(value: object) -> bool:
    return (type(value) is str and len(value) == 40 and value != "0" * 40
            and re.fullmatch("[0-9a-f]{40}", value) is not None)


def _utc(value: object) -> bool:
    return type(value) is datetime and value.tzinfo is timezone.utc


def valid_check(check: object, *, now: datetime) -> bool:
    if not (type(check) is RefCheck and _utc(now) and _utc(check.observed_at)
            and check.observed_at <= now and is_oid(check.candidate)
            and type(check.outcome) is str and check.outcome in OUTCOMES and type(check.run_effect) is str):
        return False
    if check.run_key is None:
        return check.run_effect == "unconfirmed"
    return (type(check.run_key) is str and re.fullmatch(r"[0-9a-f]{64}", check.run_key) is not None
            and (check.run_effect == "unconfirmed"
                 or (check.run_effect in ("verified_advance", "already_present") and check.outcome == "matched")
                 or (check.run_effect == "not_sent" and check.outcome in ("no_change", "ref_mismatch", "unavailable"))))


def consistent_attempt(a: RefCheck, b: RefCheck) -> bool:
    """One enrolled publisher attempt has one candidate and at most one send."""
    if a.run_key is None or a.run_key != b.run_key:
        return True
    return (a.candidate == b.candidate and
            (a.run_effect == b.run_effect or "unconfirmed" in (a.run_effect, b.run_effect)))


def valid_history(history: object, *, now: datetime) -> bool:
    if type(history) is not PublicationHistory or not valid_check(history.latest, now=now):
        return False
    last, proof = history.latest, history.last_verified
    if proof is not None and (not valid_check(proof, now=now) or proof.outcome not in VERIFIED):
        return False
    if proof is not None and not consistent_attempt(last, proof):
        return False
    if last.outcome in VERIFIED and last != proof:
        return False
    if last.outcome not in VERIFIED and proof is not None and proof.observed_at >= last.observed_at:
        return False
    advanced = history.last_advanced
    if advanced is None:
        return proof is None or proof.run_effect != "verified_advance"
    if (not valid_check(advanced, now=now) or advanced.run_effect != "verified_advance" or proof is None
            or advanced.observed_at > proof.observed_at
            or (proof.run_effect == "verified_advance" and proof.run_key != advanced.run_key)
            or (advanced.observed_at == proof.observed_at and advanced != proof)):
        return False
    return consistent_attempt(last, advanced) and consistent_attempt(proof, advanced)


def project_publication(history: object, *, now: datetime) -> dict:
    def view(check: RefCheck | None) -> dict | None:
        if check is None:
            return None
        return {"observed_at": check.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "outcome": check.outcome,
                "freshness": "stale" if now - check.observed_at > FRESH_FOR else "fresh"}

    trusted = valid_history(history, now=now)
    latest = history.latest if trusted else None
    advanced = history.last_advanced if trusted else None
    success = view(advanced)
    if success is not None:
        success["same_as_latest"] = None if latest.run_key is None else advanced.run_key == latest.run_key
    return {"scope": "public_core_main",
            "last_ref_check": view(latest),
            "last_verified_ref_match": view(history.last_verified) if trusted else None,
            "latest_run_effect": latest.run_effect if latest is not None and latest.run_key is not None else None,
            "last_verified_success": success}
