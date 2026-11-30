"""Sync-owned, persistent *do not republish* record. Not a deletion request or result."""
from __future__ import annotations

import fcntl
import os
import socket
import stat
import struct
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .artifact_lifecycle import (
    ArtifactLifecycleError, _canonical_json_bytes, _decode_json_object, _require_sha256, _write_all, sha256_bytes,
)
from .human_projection import RESULT_STAGE, ProjectionRequest
from .rejection_observer_current import PreflightKey, require_current
from .rejection_observer_handoff import _require_role, read_observer_preflight
from .rejection_observer_record import MAX_PROOF_BYTES, ObserverPreflight, parse_observer_preflight
from .rejection_sync_predelete import _originals
from .validation_rejection_cleanup import MAX_RESULT_BYTES, STAGES

_SUFFIX = ".rejected-publication-fence-v1.json"
_LIMIT = MAX_PROOF_BYTES + 512
_KIND = "no_republish_rejected_generation"


class PublicationFenceError(ArtifactLifecycleError):
    """A required guard or its evidence cannot be trusted."""


def _name(case_id: str) -> str:
    return _require_sha256(case_id, label="projection generation") + _SUFFIX


def _encoded(proof: ObserverPreflight) -> bytes:
    return _canonical_json_bytes({
        "record_version": 1, "kind": _KIND, "preflight_sha256": proof.sha256,
        "preflight": _decode_json_object(proof.to_json_bytes(), label="verified preflight"),
    })


def _parse(data: bytes, generation_id: str) -> ObserverPreflight:
    try:
        if not 0 < len(data) <= _LIMIT:
            raise ValueError
        value = _decode_json_object(data, label="publication fence")
        if (set(value) != {"record_version", "kind", "preflight_sha256", "preflight"}
                or type(value["record_version"]) is not int or value["record_version"] != 1
                or value["kind"] != _KIND or not isinstance(value["preflight"], dict)):
            raise ValueError
        inner = value["preflight"]
        proof = parse_observer_preflight(_canonical_json_bytes(inner), job_id=inner.get("job_id"),
                                         generation_id=generation_id)
        if proof.sha256 != value["preflight_sha256"] or _encoded(proof) != data:
            raise ValueError
        return proof
    except (ArtifactLifecycleError, ValueError, TypeError, RecursionError):
        raise PublicationFenceError("invalid generation publication fence") from None


def _check_result_dir(fd: int) -> None:
    s = os.fstat(fd)
    uid = os.geteuid()
    if s.st_uid not in (0, uid) or s.st_mode & stat.S_IWOTH:
        raise PublicationFenceError("untrusted Sync publication result directory")
    if not s.st_mode & stat.S_IWGRP:
        return
    # With a named Sync ACL the group mode bits are the ACL mask, not
    # necessarily the owning group's permissions. Reject *other* writers.
    try:
        acl = os.getxattr(fd, "system.posix_acl_access")
        if acl[:4] != struct.pack("<I", 2):
            raise ValueError
        for tag, bits, acl_id in struct.iter_unpack("<HHI", acl[4:]):
            if bits & 2 and tag not in (1, 16) and not (tag == 2 and acl_id == uid):
                raise ValueError
    except (OSError, ValueError, struct.error):
        raise PublicationFenceError("nonexclusive Sync publication result directory") from None


@contextmanager
def publication_gate(ai_root: Path, *, wait: bool = True) -> Iterator[int]:
    """Outer publication lock: fixed existing result directory, never a recreate-on-miss lockfile."""
    root = ai_root.absolute()
    flags = os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    rfd = os.open(root, flags | os.O_PATH)
    try:
        fd = os.open(RESULT_STAGE, flags | os.O_RDONLY, dir_fd=rfd)
        try:
            def check() -> None:
                rs = os.fstat(rfd)
                if rs.st_uid not in (0, os.geteuid()) or rs.st_mode & 0o022:
                    raise PublicationFenceError("replaceable publication state root")
                if (not os.path.samestat(rs, os.stat(root, follow_symlinks=False))
                        or not os.path.samestat(os.fstat(fd), os.stat(RESULT_STAGE, dir_fd=rfd, follow_symlinks=False))):
                    raise PublicationFenceError("publication state directory changed")
                _check_result_dir(fd)

            check()  # Don't wait on an unqualified directory.
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            check()
            yield fd
            check()
        finally:
            os.close(fd)  # also releases flock on exception or process exit
    finally:
        os.close(rfd)


def _entry_bytes(fd: int, name: str, *, limit: int, fence: bool = False) -> bytes | None:
    """Only ENOENT on opening this name means missing. Read the same pinned regular fd."""
    try:
        src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise PublicationFenceError("unsafe publication evidence") from None
    try:
        before = os.fstat(src)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= limit
                or (fence and (before.st_uid != os.geteuid() or stat.S_IMODE(before.st_mode) != 0o400))):
            raise PublicationFenceError("unsafe publication evidence")
        with os.fdopen(src, "rb", closefd=False) as f:
            data = f.read(limit + 1)
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (len(data) != before.st_size or not os.path.samestat(before, current)
                or before.st_ctime_ns != current.st_ctime_ns):
            raise PublicationFenceError("publication evidence changed during read")
        return data
    except OSError:
        raise PublicationFenceError("publication evidence unavailable") from None
    finally:
        os.close(src)


def _record(fd: int, generation_id: str) -> ObserverPreflight | None:
    data = _entry_bytes(fd, _name(generation_id), limit=_LIMIT, fence=True)
    return None if data is None else _parse(data, generation_id)


def suppression_reason(fd: int, digest: str, request: ProjectionRequest) -> str | None:
    """Called before the first DAV operation, under publication_gate. Missing receipts do not clear a fence."""
    if request.stage not in STAGES:
        return None
    try:
        record = _record(fd, request.case_id)
    except PublicationFenceError:
        return "unverified"
    if record is None:
        return None
    target = record.attestation.targets[STAGES.index(request.stage)]
    if (target.path, target.request_sha256, target.content_sha256) != (
        request.target_path, digest, request.content_sha256,
    ):
        # Another request for an already fenced name must not resurrect it.
        # This is a contradiction, not a successful replay or publication.
        return "conflict"
    # The receipt was fully verified at installation. Its absence must not
    # enable a PUT, but different bytes at the same receipt name matter even
    # if they still say "created". Do not parse or adopt the replacement.
    try:
        receipt = _entry_bytes(fd, f"{digest}.projection-result.json", limit=MAX_RESULT_BYTES)
    except PublicationFenceError:
        return "unverified"
    if receipt is not None and sha256_bytes(receipt) != target.result_sha256:
        return "conflict"
    return "suppressed"


def store_sync_record(fd: int, name: str, data: bytes) -> None:
    """No-replace commit of a bounded private slot. Caller holds publication_gate."""
    if not name.isascii() or not name.endswith(".json") or "/" in name or "\x00" in name or not 0 < len(data) <= _LIMIT:
        raise PublicationFenceError("invalid Sync record")
    tmp = os.open(".", os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600, dir_fd=fd)
    try:
        _write_all(tmp, data)
        os.fchmod(tmp, 0o400)
        os.fsync(tmp)
        try:
            os.link(f"/proc/self/fd/{tmp}", name, dst_dir_fd=fd, follow_symlinks=True)
        except FileExistsError:
            pass  # no replacement; verify exact contents below
    finally:
        os.close(tmp)
    if _entry_bytes(fd, name, limit=_LIMIT, fence=True) != data:
        raise PublicationFenceError("conflicting Sync record")
    os.fsync(fd)


def _commit(fd: int, proof: ObserverPreflight) -> None:
    data = _encoded(proof)
    if _parse(data, proof.generation_id) != proof:
        raise PublicationFenceError("invalid publication fence")
    store_sync_record(fd, _name(proof.generation_id), data)


def require_publication_fence(fd: int, proof: ObserverPreflight) -> None:
    """Never turn a missing marker into a new one while attempting a deletion."""
    if _record(fd, proof.generation_id) != proof:
        raise PublicationFenceError("matching publication fence required")
    os.fsync(fd)  # includes visible slots from an interrupted previous directory fsync


def install_publication_fence(
    ai_root: Path, key: PreflightKey, *, observer_uid: int, sync_uid: int, current_channel: socket.socket,
) -> str:
    """Explicit Sync-local action. Current proof required for new installation; no DAV or deletion."""
    roles = {"observer_uid": observer_uid, "sync_uid": sync_uid}
    _require_role(observer_uid, sync_uid, writer=False)
    with publication_gate(ai_root) as fd:
        old = _record(fd, key.generation_id)
        if old is not None:
            if old.job_id != key.job_id or old.sha256 != key.sha256:
                raise PublicationFenceError("publication fence already binds different evidence")
            os.fsync(fd)
            return "already_fenced"  # historical, not a new current-generation verdict
        proof = read_observer_preflight(ai_root, job_id=key.job_id, generation_id=key.generation_id,
                                        expected_sha256=key.sha256, **roles)
        _originals(ai_root, proof)
        # Publisher drained before this challenge. Do not hold the canonical
        # lock while the distinct Observer takes it for its fresh verification.
        require_current(current_channel, key, phase="publication_fence", **roles)
        _commit(fd, proof)
        return "fenced"
