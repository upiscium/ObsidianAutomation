"""Read-only, bounded projection of cleanup journal observations."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from .artifact_lifecycle import ArtifactLifecycleError, _canonical_json_bytes, _decode_json_object
from .cleanup_status_path import MAX_BYTES, check_leaf, no_acl, status_directory, unprivileged_uid, valid_source

STAGES = ("input", "context", "generation", "validation")
MAX_CASES = 32
HOLDS = {"target_reappeared", "ack_not_absent", "content_changed", "etag_changed", "unexpected_absence"}
_FIELDS = {"record_version", "kind", "observed_at", "coverage", "cases"}


def _exact_keys(value: dict, keys: set[str]) -> bool:
    return set(value) == keys


def parse_cleanup_snapshot(data: bytes) -> dict:
    if type(data) is not bytes or len(data) > MAX_BYTES:
        raise ValueError("invalid cleanup snapshot")
    try:
        value = _decode_json_object(data, label="cleanup snapshot")
        if _canonical_json_bytes(value) != data or not _exact_keys(value, _FIELDS):
            raise ValueError("invalid cleanup snapshot")
        if type(value["record_version"]) is not int or value["record_version"] != 1:
            raise ValueError("invalid cleanup snapshot")
        if value["kind"] != "cleanup_journal_observation":
            raise ValueError("invalid cleanup snapshot")
        observed = value["observed_at"]
        if type(observed) is not str or len(observed) != 20:
            raise ValueError("invalid cleanup snapshot")
        parsed = datetime.strptime(observed, "%Y-%m-%dT%H:%M:%SZ")
        if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != observed:
            raise ValueError("invalid cleanup snapshot")
        coverage, cases = value["coverage"], value["cases"]
        if coverage not in ("complete", "partial", "unknown") or type(coverage) is not str:
            raise ValueError("invalid cleanup snapshot")
        if type(cases) is not list or len(cases) > MAX_CASES or (coverage == "unknown" and cases):
            raise ValueError("invalid cleanup snapshot")
        ids = []
        for case in cases:
            if type(case) is not dict or not _exact_keys(case, {"generation_id", "targets"}):
                raise ValueError("invalid cleanup snapshot")
            gid, targets = case["generation_id"], case["targets"]
            if type(gid) is not str or len(gid) != 64 or any(c not in "0123456789abcdef" for c in gid):
                raise ValueError("invalid cleanup snapshot")
            ids.append(gid)
            if targets is None:
                if coverage != "partial":
                    raise ValueError("invalid cleanup snapshot")
                continue
            if type(targets) is not list or len(targets) != 4:
                raise ValueError("invalid cleanup snapshot")
            settled_prior = True
            hold_seen = False
            for stage, target in zip(STAGES, targets):
                if type(target) is not dict or not _exact_keys(target, {"stage", "attempt", "reply", "settled", "hold"}):
                    raise ValueError("invalid cleanup snapshot")
                attempt, reply, settled, hold = target["attempt"], target["reply"], target["settled"], target["hold"]
                if target["stage"] != stage or type(attempt) is not int or not 0 <= attempt <= 2:
                    raise ValueError("invalid cleanup snapshot")
                if hold is not None and (type(hold) is not str or hold not in HOLDS or hold_seen):
                    raise ValueError("invalid cleanup snapshot")
                hold_seen |= hold is not None
                if attempt == 0:
                    if reply is not None or settled is not None:
                        raise ValueError("invalid cleanup snapshot")
                    settled_prior = False
                    continue
                if not settled_prior or (reply is not None and reply != "unknown" and (type(reply) is not int or not 200 <= reply <= 599)):
                    raise ValueError("invalid cleanup snapshot")
                if settled not in (None, "absent_after_ack", "absent_after_uncertain"):
                    raise ValueError("invalid cleanup snapshot")
                if settled == "absent_after_ack" and reply not in (200, 204):
                    raise ValueError("invalid cleanup snapshot")
                if settled == "absent_after_uncertain" and not (reply == "unknown" or (type(reply) is int and (reply == 404 or reply >= 500))):
                    raise ValueError("invalid cleanup snapshot")
                settled_prior = settled is not None
        if ids != sorted(set(ids)):
            raise ValueError("invalid cleanup snapshot")
        return value
    except (KeyError, TypeError, ValueError, ArtifactLifecycleError, RecursionError):
        raise ValueError("invalid cleanup snapshot") from None


def _read(path: Path, sync_uid: int) -> bytes:
    if unprivileged_uid() == sync_uid:
        raise ValueError("separate Dashboard identity required")
    with status_directory(path, sync_uid) as (current, gid):
        before = os.stat(path.name, dir_fd=current, follow_symlinks=False)
        check_leaf(before, sync_uid, gid)
        leaf = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
        try:
            info = os.fstat(leaf)
            check_leaf(info, sync_uid, gid)
            no_acl(leaf)
            if not os.path.samestat(before, info) or not 0 < info.st_size <= MAX_BYTES:
                raise ValueError("snapshot changed or out of bounds")
            with os.fdopen(leaf, "rb", closefd=False) as f:
                data = f.read(MAX_BYTES + 1)
            after = os.stat(path.name, dir_fd=current, follow_symlinks=False)
            if (len(data) != info.st_size or not os.path.samestat(info, after)
                    or info.st_ctime_ns != after.st_ctime_ns):
                raise ValueError("snapshot changed")
            return data
        finally:
            os.close(leaf)


def load_cleanup_status(*, path: Path | None = None, sync_uid: int | None = None, now: datetime | None = None) -> dict:
    empty = {"freshness": "unavailable", "coverage": "unknown", "observed_at": None, "cases": []}
    if path is None and sync_uid is None:
        return {**empty, "freshness": "disabled"}
    if not valid_source(path, sync_uid):
        return {**empty, "freshness": "invalid"}
    try:
        raw = _read(path, sync_uid)
    except (OSError, ValueError):
        return empty
    try:
        parsed = parse_cleanup_snapshot(raw)
    except ValueError:
        return {**empty, "freshness": "invalid"}
    stamp = parsed["observed_at"]
    then = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if not isinstance(current, datetime) or current.utcoffset() is None:
        return {**empty, "freshness": "invalid"}
    age = (current.astimezone(timezone.utc) - then).total_seconds()
    if age < 0:
        return {**empty, "freshness": "invalid", "observed_at": stamp}
    if age >= 900:
        return {**empty, "freshness": "stale", "observed_at": stamp}
    cases = []
    for case in parsed["cases"]:
        targets = case["targets"]
        projected = None if targets is None else []
        if targets is not None:
            for t in targets:
                reply, settled, attempt = t["reply"], t["settled"], t["attempt"]
                if settled:
                    state = settled
                elif attempt == 0:
                    state = "not_attempted"
                elif reply is None:
                    state = "reply_missing"
                elif reply == "unknown":
                    state = "response_unknown"
                elif reply == 404 or reply >= 500:
                    state = "http_uncertain"
                elif reply in (200, 204):
                    state = "awaiting_readback"
                elif reply == 412:
                    state = "conflict_412"
                else:
                    state = "refused_http"
                projected.append({"stage": t["stage"], "attempt": attempt, "state": state,
                                  "http_status": reply if type(reply) is int else None, "hold": t["hold"]})
        cases.append({"generation_id": case["generation_id"], "targets": projected})
    return {"freshness": "fresh", "coverage": parsed["coverage"], "observed_at": stamp, "cases": cases}
