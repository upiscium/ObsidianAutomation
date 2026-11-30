"""Unwired Linux Observer -> Sync handoff. No provider I/O or cleanup executor."""
from __future__ import annotations

import errno
import os
import stat
import struct
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator

from .artifact_lifecycle import _require_sha256, sha256_bytes
from .production_io import canonical_io_lock_observer
from .rejection_observer_record import (
    MAX_PROOF_BYTES, ObserverPreflight, parse_observer_preflight, prepare_observer_preflight,
)
from .validation_rejection_cleanup import MAX_SCAN, RejectionCleanupError

_STAGE = "18-Rejection-Preflight"
_ROLE = "observer"
_DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_ACL = "system.posix_acl_access"
_UNDEFINED = 0xFFFFFFFF


def _require_role(observer: int, sync: int, *, writer: bool) -> None:
    if (any(type(uid) is not int or not 0 < uid < _UNDEFINED for uid in (observer, sync))
            or observer == sync):
        raise RejectionCleanupError("distinct configured non-root role UIDs required")
    expected = observer if writer else sync
    if os.getresuid() != (expected,) * 3:
        raise RejectionCleanupError("preflight handoff role mismatch")
    with open("/proc/self/status", "rb") as stream:
        caps = {}
        for line in stream:
            key, _, value = line.partition(b":")
            if key in (b"CapEff", b"CapPrm"):
                caps[key] = int(value, 16)
    if len(caps) != 2 or any(caps.values()):
        raise RejectionCleanupError("unprivileged preflight handoff role required")


def _access_acl(sync: int, *, directory: bool) -> bytes:
    # Linux POSIX ACL xattr v2: user_obj, named user, group_obj, mask, other.
    # Use IDs, not NSS names. Never change an ancestor, an existing proof or a host ACL.
    owner, reader = (7, 5) if directory else (4, 4)
    entries = ((1, owner, _UNDEFINED), (2, reader, sync), (4, 0, _UNDEFINED),
               (16, reader, _UNDEFINED), (32, 0, _UNDEFINED))
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


def _require_custody(fd: int, observer: int, sync: int, *, directory: bool, links: int = 1) -> None:
    s = os.fstat(fd)
    if directory:
        try:
            os.getxattr(fd, "system.posix_acl_default")
        except OSError as exc:
            if exc.errno != errno.ENODATA:
                raise
        else:
            raise RejectionCleanupError("Observer proof directory must not grant inherited access")
        safe = stat.S_ISDIR(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o750
    else:
        safe = (stat.S_ISREG(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o440
                and s.st_nlink == links and 0 < s.st_size <= MAX_PROOF_BYTES)
    if not safe or s.st_uid != observer or os.getxattr(fd, _ACL) != _access_acl(sync, directory=directory):
        raise RejectionCleanupError("unsafe Observer proof custody")


@contextmanager
def _directory(root: Path, observer: int, sync: int) -> Iterator[int]:
    """The configured root's ancestry is administrator-controlled. Do not traverse symlink children."""
    root = root.absolute()
    with ExitStack() as stack:
        def owned_fd(name, flags, parent=None):
            fd = os.open(name, flags | _DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        root_fd = owned_fd(root, os.O_PATH)
        stage_fd = owned_fd(_STAGE, os.O_PATH, root_fd)

        def check_anchors():
            for anchor in (root_fd, stage_fd):
                info = os.fstat(anchor)
                if info.st_uid != 0 or info.st_mode & 0o022:
                    raise RejectionCleanupError("Observer proof parent is not administrator-controlled")

        check_anchors()
        out = owned_fd(_ROLE, os.O_RDONLY, stage_fd)
        _require_custody(out, observer, sync, directory=True)
        yield out
        # A mount/provisioning change cannot silently turn a disconnected
        # private-directory write into a successful handoff at the configured path.
        for name, fd, parent in ((root, root_fd, None), (_STAGE, stage_fd, root_fd), (_ROLE, out, stage_fd)):
            if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)):
                raise RejectionCleanupError("proof directory identity changed")
        check_anchors()
        _require_custody(out, observer, sync, directory=True)


def _name(job: str, generation: str) -> str:
    return (f"{_require_sha256(job, label='job ID')}.{_require_sha256(generation, label='generation ID')}"
            ".rejection-preflight-v2.json")


def _read_at(parent: int, name: str, observer: int, sync: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    try:
        _require_custody(fd, observer, sync, directory=False)
        before = os.fstat(fd)
        with os.fdopen(fd, "rb", closefd=False) as reader:
            data = reader.read(MAX_PROOF_BYTES + 1)
        _require_custody(fd, observer, sync, directory=False)
        after = os.fstat(fd)
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (len(data) != before.st_size or after.st_size != len(data)
                or before.st_ctime_ns != after.st_ctime_ns or not os.path.samestat(current, after)):
            raise RejectionCleanupError("Observer proof changed during read")
        return data
    finally:
        os.close(fd)


def _publish_at(parent: int, name: str, data: bytes, observer: int, sync: int) -> None:
    # Existing entries are never rewritten or chmod'ed. A missing name is
    # the only condition in which we may attempt a fresh no-replace link.
    try:
        stored = _read_at(parent, name, observer, sync)
    except FileNotFoundError:
        stored = None
    if stored is None:
        # No named staging file: even abrupt process death only drops the
        # anonymous inode. There is nothing to search for, adopt or delete.
        fd = os.open(".", os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600, dir_fd=parent)
        try:
            view = memoryview(data)
            while view:
                count = os.write(fd, view)
                if count <= 0:
                    raise RejectionCleanupError("short Observer proof write")
                view = view[count:]
            # Set and verify the *final* narrowly readable ACL before linking.
            os.setxattr(fd, _ACL, _access_acl(sync, directory=False))
            _require_custody(fd, observer, sync, directory=False, links=0)
            os.fsync(fd)
            try:
                # Linux linkat(AT_SYMLINK_FOLLOW) to our own pinned fd. No
                # CAP_DAC_READ_SEARCH needed, no overwrite/fallback on error.
                os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=parent, follow_symlinks=True)
            except FileExistsError:
                pass
        finally:
            os.close(fd)
        stored = _read_at(parent, name, observer, sync)
    if stored != data:
        raise RejectionCleanupError("conflicting immutable Observer preflight")
    # Also required on exact replay after visibility but before this fsync.
    os.fsync(parent)


def store_observer_preflight(
    ai_root: Path, *, job_id: str, generation_id: str, observer_uid: int, sync_uid: int,
    max_scan: int = MAX_SCAN,
) -> tuple[ObserverPreflight, Path]:
    """Rebuild from current evidence under the existing read-only flock. Never accept proof bytes as input."""
    name = _name(job_id, generation_id)
    try:
        _require_role(observer_uid, sync_uid, writer=True)
        with _directory(ai_root, observer_uid, sync_uid) as parent, canonical_io_lock_observer(ai_root):
            proof = prepare_observer_preflight(ai_root, job_id=job_id, generation_id=generation_id,
                                               max_scan=max_scan)
            _publish_at(parent, name, proof.to_json_bytes(), observer_uid, sync_uid)
        return proof, ai_root.absolute() / _STAGE / _ROLE / name
    except OSError:
        raise RejectionCleanupError("Observer preflight publication unavailable") from None


def read_observer_preflight(
    ai_root: Path, *, job_id: str, generation_id: str, expected_sha256: str,
    observer_uid: int, sync_uid: int,
) -> ObserverPreflight:
    """Exact-address historical read. No SQLite, producer scan, flock, fsync, writes or remote calls."""
    name = _name(job_id, generation_id)
    expected = _require_sha256(expected_sha256, label="expected preflight SHA")
    try:
        _require_role(observer_uid, sync_uid, writer=False)
        with _directory(ai_root, observer_uid, sync_uid) as parent:
            data = _read_at(parent, name, observer_uid, sync_uid)
        if sha256_bytes(data) != expected:
            raise RejectionCleanupError("Observer preflight digest mismatch")
        return parse_observer_preflight(data, job_id=job_id, generation_id=generation_id)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise RejectionCleanupError("expected Observer preflight is missing") from None
        raise RejectionCleanupError("Observer preflight unavailable") from None
