"""Fixed #317 handoff. The Dashboard never opens private promotion state.

Neither side provisions a directory, changes an ACL or uses a request path.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import os
import pwd
import secrets
import stat

from .core_audit_observation import (
    POLICY_MISMATCH_REASON, CoreAuditObservation, CoreCheckpointHistory, CorePolicyMismatch,
    project_checkpoint_history, project_core_audit, project_policy_mismatch,
)
from .core_ordered_observation import (CONFLICT_REASON, CoreConflictObservation, CoreOrderedObservation,
                                       project_conflict, project_ordered)

_PARENTS = ("var", "lib", "obsidian-core-promotion-status")
_LEAF = "last-managed-audit.json"
_ORDERED_LEAF = "last-ordered-promotion.json"
_CONFLICT_LEAF = "last-ordered-conflict.json"
_POLICY_LEAF = "last-policy-mismatch.json"
_HISTORY_LEAF = "last-checkpoint-history.json"
_LIMIT = 1024
_DIR = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_DIRECTORY


def _producer_uid() -> int:
    uid = pwd.getpwnam("obsidian-core-promoter").pw_uid
    if uid <= 0:
        raise ValueError("unsafe_status_issuer")
    return uid


def _safe_directory(dfd: int, owner: int) -> None:
    s = os.fstat(dfd)
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != owner or s.st_mode & 0o022:
        raise ValueError("unsafe_status_directory")


@contextmanager
def _directory(uid: int):
    fd = os.open("/", _DIR)
    try:
        for index, name in enumerate(_PARENTS):
            child = os.open(name, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            _safe_directory(fd, uid if index == len(_PARENTS) - 1 else 0)
        yield fd
    finally:
        os.close(fd)


def _encode(e: CoreAuditObservation) -> bytes:
    if type(e) is not CoreAuditObservation or project_core_audit(e, now=e.observed_at)["freshness"] != "fresh":
        raise ValueError("invalid_audit_record")
    scope = e.scope_sha256  # project_core_audit already checked the exact optional digest
    record = {"version": 1 if scope is None else 2, "core_commit": e.core_commit, "plan_sha256": e.plan_sha256,
              "observed_at": e.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
              "audited_files": e.audited_files, "drift_count": e.drift_count}
    if scope is not None:
        record["scope_sha256"] = scope
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _decode(data: bytes) -> CoreAuditObservation:
    record = json.loads(data)
    if type(record) is not dict or type(record.get("version")) is not int or record["version"] not in (1, 2):
        raise ValueError("invalid_audit_record")
    version = record["version"]
    stamp = record["observed_at"]
    if type(stamp) is not str or not stamp.endswith("Z"):
        raise ValueError("invalid_audit_record")
    when = datetime.fromisoformat(stamp[:-1] + "+00:00")
    args = (when, record["core_commit"], record["plan_sha256"], record["audited_files"], record["drift_count"])
    e = CoreAuditObservation(*args) if version == 1 else CoreAuditObservation(*args, record["scope_sha256"])
    if _encode(e) != data:  # duplicate/extra/missing/noncanonical fields
        raise ValueError("invalid_audit_record")
    return e


def _file_key(s, uid):
    if (not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_uid != uid
            or stat.S_IMODE(s.st_mode) not in (0o600, 0o640) or not 0 < s.st_size <= _LIMIT):
        raise ValueError("unsafe_audit_record")
    return s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns, s.st_mtime_ns


def _read_leaf_at(dfd: int, uid: int, leaf: str, decode):
    _safe_directory(dfd, uid)
    fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dfd)
    with os.fdopen(fd, "rb") as reader:
        before = _file_key(os.fstat(fd), uid)
        data = reader.read(_LIMIT + 1)
        if (len(data) != before[2] or _file_key(os.fstat(fd), uid) != before
                or _file_key(os.stat(leaf, dir_fd=dfd, follow_symlinks=False), uid) != before):
            raise ValueError("audit_record_changed")
        return decode(data)


def _read_at(dfd: int, uid: int) -> CoreAuditObservation:
    return _read_leaf_at(dfd, uid, _LEAF, _decode)


def _decode_ordered(data: bytes) -> CoreOrderedObservation:
    record = json.loads(data)
    stamp = record["verified_at"]
    if type(stamp) is not str or not stamp.endswith("Z"):
        raise ValueError("invalid_ordered_record")
    e = CoreOrderedObservation(datetime.fromisoformat(stamp[:-1] + "+00:00"),
        record["base_commit"], record["head_commit"], record["scope_sha256"], record["receipt_sha256"],
        record["applied"], record["recovered"], record["already_applied"])
    if _encode_ordered(e) != data:
        raise ValueError("invalid_ordered_record")
    return e


def _encode_ordered(e: CoreOrderedObservation) -> bytes:
    if type(e) is not CoreOrderedObservation or project_ordered(e, now=e.verified_at) is None:
        raise ValueError("invalid_ordered_record")
    record = {"version": 1, "verified_at": e.verified_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
              "base_commit": e.base_commit, "head_commit": e.head_commit, "scope_sha256": e.scope_sha256,
              "receipt_sha256": e.receipt_sha256, "applied": e.applied, "recovered": e.recovered,
              "already_applied": e.already_applied}
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _read_ordered_at(dfd: int, uid: int) -> CoreOrderedObservation:
    return _read_leaf_at(dfd, uid, _ORDERED_LEAF, _decode_ordered)


def _encode_conflict(e: CoreConflictObservation) -> bytes:
    if type(e) is not CoreConflictObservation or project_conflict(e, now=e.observed_at) is None:
        raise ValueError("invalid_conflict_record")
    record = {"version": 1, "observed_at": e.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
              "base_commit": e.base_commit, "head_commit": e.head_commit, "scope_sha256": e.scope_sha256,
              "plan_sha256": e.plan_sha256, "reason": CONFLICT_REASON}
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _decode_conflict(data: bytes) -> CoreConflictObservation:
    record = json.loads(data)
    if (type(record) is not dict or type(record.get("version")) is not int or record["version"] != 1
            or record.get("reason") != CONFLICT_REASON or type(record.get("observed_at")) is not str
            or not record["observed_at"].endswith("Z")):
        raise ValueError("invalid_conflict_record")
    e = CoreConflictObservation(datetime.fromisoformat(record["observed_at"][:-1] + "+00:00"),
        record["base_commit"], record["head_commit"], record["scope_sha256"], record["plan_sha256"], record["reason"])
    if _encode_conflict(e) != data:
        raise ValueError("invalid_conflict_record")
    return e


def _read_conflict_at(dfd: int, uid: int) -> CoreConflictObservation:
    return _read_leaf_at(dfd, uid, _CONFLICT_LEAF, _decode_conflict)


def _encode_policy(e: CorePolicyMismatch) -> bytes:
    if type(e) is not CorePolicyMismatch or project_policy_mismatch(e, now=e.observed_at) is None:
        raise ValueError("invalid_policy_record")
    record = {"version": 1, "kind": "policy_mismatch",
              "observed_at": e.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
              "checkpoint_commit": e.checkpoint_commit, "source_commit": e.source_commit,
              "reason": POLICY_MISMATCH_REASON}
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _decode_policy(data: bytes) -> CorePolicyMismatch:
    record = json.loads(data)
    if (type(record) is not dict or type(record.get("version")) is not int or record["version"] != 1
            or record.get("kind") != "policy_mismatch" or record.get("reason") != POLICY_MISMATCH_REASON
            or type(record.get("observed_at")) is not str or not record["observed_at"].endswith("Z")):
        raise ValueError("invalid_policy_record")
    e = CorePolicyMismatch(datetime.fromisoformat(record["observed_at"][:-1] + "+00:00"),
                           record["checkpoint_commit"], record["source_commit"])
    if _encode_policy(e) != data:
        raise ValueError("invalid_policy_record")
    return e


def _read_policy_at(dfd: int, uid: int) -> CorePolicyMismatch:
    return _read_leaf_at(dfd, uid, _POLICY_LEAF, _decode_policy)


def _write_local_check(dfd, uid, leaf, event, *, encode, decode, not_newer):
    """Under the producer lock. Neither a different check nor an old timestamp can replace the slot."""
    _safe_directory(dfd, uid)
    if uid != os.geteuid():
        raise ValueError("wrong_status_issuer")
    data = encode(event)
    try:
        old = _read_leaf_at(dfd, uid, leaf, decode)
    except FileNotFoundError:
        old = None
    if old == event:
        os.fsync(dfd)  # exact visible replay may follow a failed post-rename directory fsync
        return
    if old is not None and old.observed_at >= event.observed_at:
        raise ValueError(not_newer)
    _write_leaf_at(dfd, uid, leaf, data)


def _write_policy_at(dfd: int, uid: int, e: CorePolicyMismatch) -> None:
    _write_local_check(dfd, uid, _POLICY_LEAF, e, encode=_encode_policy, decode=_decode_policy,
                       not_newer="policy_record_not_newer")


def read_last_policy_mismatch() -> CorePolicyMismatch | None:
    try:
        uid = _producer_uid()
        with _directory(uid) as fd:
            return _read_policy_at(fd, uid)
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        return None


def record_last_policy_mismatch(e: CorePolicyMismatch) -> None:
    uid = _producer_uid()
    with _directory(uid) as fd:
        _write_policy_at(fd, uid, e)


def _encode_history(e: CoreCheckpointHistory) -> bytes:
    if type(e) is not CoreCheckpointHistory or project_checkpoint_history(e, now=e.observed_at) is None:
        raise ValueError("invalid_history_record")
    record = {"version": 1, "kind": "checkpoint_history",
              "observed_at": e.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
              "checkpoint_commit": e.checkpoint_commit, "source_commit": e.source_commit,
              "relation": e.relation}
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _decode_history(data: bytes) -> CoreCheckpointHistory:
    record = json.loads(data)
    if (type(record) is not dict or type(record.get("version")) is not int or record["version"] != 1
            or record.get("kind") != "checkpoint_history" or type(record.get("observed_at")) is not str
            or not record["observed_at"].endswith("Z")):
        raise ValueError("invalid_history_record")
    e = CoreCheckpointHistory(datetime.fromisoformat(record["observed_at"][:-1] + "+00:00"),
                              record["checkpoint_commit"], record["source_commit"], record["relation"])
    if _encode_history(e) != data:
        raise ValueError("invalid_history_record")
    return e


def _read_history_at(fd: int, uid: int) -> CoreCheckpointHistory:
    return _read_leaf_at(fd, uid, _HISTORY_LEAF, _decode_history)


def _write_history_at(fd: int, uid: int, event: CoreCheckpointHistory) -> None:
    _write_local_check(fd, uid, _HISTORY_LEAF, event, encode=_encode_history, decode=_decode_history,
                       not_newer="history_record_not_newer")


def read_checkpoint_history() -> CoreCheckpointHistory | None:
    try:
        uid = _producer_uid()
        with _directory(uid) as fd:
            return _read_history_at(fd, uid)
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        return None


def record_checkpoint_history(event: CoreCheckpointHistory) -> None:
    uid = _producer_uid()
    with _directory(uid) as fd:
        _write_history_at(fd, uid, event)


def _write_conflict_at(dfd: int, uid: int, e: CoreConflictObservation) -> None:
    _safe_directory(dfd, uid)
    if uid != os.geteuid():
        raise ValueError("wrong_status_issuer")
    data = _encode_conflict(e)
    try:
        old = _read_conflict_at(dfd, uid)
    except FileNotFoundError:
        old = None
    if old == e:
        return
    if old is not None and old.observed_at >= e.observed_at:
        raise ValueError("conflict_record_not_newer")
    _write_leaf_at(dfd, uid, _CONFLICT_LEAF, data)


def read_last_conflict() -> CoreConflictObservation | None:
    try:
        uid = _producer_uid()
        with _directory(uid) as fd:
            return _read_conflict_at(fd, uid)
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        return None


def record_last_conflict(e: CoreConflictObservation) -> None:
    uid = _producer_uid()
    with _directory(uid) as fd:
        _write_conflict_at(fd, uid, e)


def _write_leaf_at(dfd: int, uid: int, leaf: str, data: bytes) -> None:
    _safe_directory(dfd, uid)
    if uid != os.geteuid():
        raise ValueError("wrong_status_issuer")
    tmp = ".new-" + secrets.token_hex(16)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_WRONLY, 0o640, dir_fd=dfd)
    try:
        with os.fdopen(fd, "wb") as writer:
            writer.write(data)
            writer.flush()
            os.fsync(fd)
            _file_key(os.fstat(fd), uid)
        os.replace(tmp, leaf, src_dir_fd=dfd, dst_dir_fd=dfd)
        os.fsync(dfd)
    finally:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass


def _write_ordered_at(dfd: int, uid: int, e: CoreOrderedObservation) -> None:
    _safe_directory(dfd, uid)
    if uid != os.geteuid():
        raise ValueError("wrong_status_issuer")
    data = _encode_ordered(e)
    try:
        old = _read_ordered_at(dfd, uid)
    except FileNotFoundError:
        old = None
    if old == e:
        return
    if old is not None and (old.verified_at >= e.verified_at or old.receipt_sha256 == e.receipt_sha256):
        raise ValueError("ordered_record_not_newer")
    _write_leaf_at(dfd, uid, _ORDERED_LEAF, data)


def read_last_ordered() -> CoreOrderedObservation | None:
    try:
        uid = _producer_uid()
        with _directory(uid) as fd:
            return _read_ordered_at(fd, uid)
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        return None


def record_last_ordered(e: CoreOrderedObservation) -> None:
    uid = _producer_uid()
    with _directory(uid) as fd:
        _write_ordered_at(fd, uid, e)


def read_last_audit() -> CoreAuditObservation | None:
    try:
        uid = _producer_uid()
        with _directory(uid) as fd:
            return _read_at(fd, uid)
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        return None


def _write_at(dfd: int, uid: int, audit: CoreAuditObservation) -> None:
    """Called under the promoter lock. Never reset or replace invalid evidence."""
    _safe_directory(dfd, uid)
    if uid != os.geteuid():
        raise ValueError("wrong_status_issuer")
    data = _encode(audit)
    try:
        old = _read_at(dfd, uid)
    except FileNotFoundError:
        old = None
    if old == audit:
        return
    if old is not None and old.observed_at >= audit.observed_at:
        raise ValueError("audit_record_not_newer")
    _write_leaf_at(dfd, uid, _LEAF, data)


def record_last_audit(audit: CoreAuditObservation) -> None:
    uid = _producer_uid()
    with _directory(uid) as fd:
        _write_at(fd, uid, audit)
