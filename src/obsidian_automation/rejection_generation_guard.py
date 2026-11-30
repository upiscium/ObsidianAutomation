"""Cooperative generation pin for an explicitly provisioned synthetic cleanup root."""
from __future__ import annotations

import fcntl
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .artifact_lifecycle import ArtifactLifecycleError, _require_sha256


def guard_name(job_id: str) -> str:
    return f".{_require_sha256(job_id, label='generation guard job')}.oa309-fixture-v1.lock"


def guard_bytes(job_id: str) -> bytes:
    return b"oa309:synthetic-generation-guard:v1:" + _require_sha256(job_id, label="guard job").encode("ascii") + b"\n"


class GenerationGuardError(ArtifactLifecycleError):
    pass


@contextmanager
def generation_guard(root: Path, job_id: str, *, regenerating: bool):
    """Shared through the Sync effect, exclusive through Scheduler regeneration.

    Only the fixture supervisor provisions this file, before admitting either
    participant. No missing-file creation or new authority on ordinary roots.
    """
    root = root.absolute()
    name, expected = guard_name(job_id), guard_bytes(job_id)
    if regenerating:
        try:
            (root / name).lstat()
        except FileNotFoundError:
            # Provisioning/unprovisioning is offline. Keep ordinary roots
            # out of the experimental protocol, including on non-Linux hosts.
            yield
            return
    parent = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        except FileNotFoundError:
            raise GenerationGuardError("generation_guard_missing") from None
        try:
            def check():
                s = os.fstat(fd)
                p = os.fstat(parent)
                if (p.st_uid != 0 or p.st_mode & 0o022 or not os.path.samestat(p, root.lstat())
                        or s.st_uid != 0 or not stat.S_ISREG(s.st_mode) or stat.S_IMODE(s.st_mode) != 0o440
                        or s.st_nlink != 1 or s.st_size != len(expected)
                        or os.pread(fd, len(expected) + 1, 0) != expected
                        or not os.path.samestat(s, os.stat(name, dir_fd=parent, follow_symlinks=False))):
                    raise GenerationGuardError("generation_guard_unqualified")
            check()
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if regenerating else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError:
                raise GenerationGuardError("generation_busy") from None
            check()
            yield
            check()
        finally:
            os.close(fd)
    finally:
        os.close(parent)
