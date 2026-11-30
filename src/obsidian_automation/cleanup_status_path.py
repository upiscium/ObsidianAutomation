"""Filesystem contract for the sanitized snapshot (never the private Sync journal). Linux only."""
from __future__ import annotations

import errno
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

STATUS_NAME = "cleanup-status.json"
MAX_BYTES = 64 * 1024


def valid_id(value) -> bool:
    return type(value) is int and 0 < value < 0xffffffff


def valid_source(path, sync_uid) -> bool:
    return (isinstance(path, Path) and path.anchor == "/" and len(path.parts) >= 3
            and ".." not in path.parts and path.name == STATUS_NAME and valid_id(sync_uid))


def unprivileged_uid() -> int:
    uid = os.geteuid()
    if not valid_id(uid) or os.getresuid() != (uid,) * 3:
        raise ValueError("non-root role required")
    with open("/proc/self/status", "rb") as f:
        caps = {key: int(bits, 16) for line in f for key, _, bits in [line.partition(b":")]
                if key in (b"CapPrm", b"CapEff")}
    if caps != {b"CapPrm": 0, b"CapEff": 0}:
        raise ValueError("unprivileged role required")
    return uid


def no_acl(fd: int, *, directory: bool = False) -> None:
    for attr in (("access", "default") if directory else ("access",)):
        try:
            os.getxattr(fd, "system.posix_acl_" + attr)
        except OSError as exc:
            if exc.errno != errno.ENODATA:
                raise
        else:
            raise ValueError("private group-only handoff required")


@contextmanager
def status_directory(path: Path, sync_uid: int, *, writing: bool = False):
    """Pin every component, including traverse-only parents; recheck them before accepting the result."""
    if not valid_source(path, sync_uid):
        raise ValueError("invalid snapshot configuration")
    with ExitStack() as stack:
        def opendir(name, parent=None, *, final=False):
            fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC |
                         (os.O_RDONLY if final and writing else os.O_PATH), dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        fd = opendir("/")
        chain = []
        parts = path.parent.parts[1:]
        for i, part in enumerate(parts, start=1):
            child = opendir(part, fd, final=i == len(parts))
            chain.append((fd, part, child))
            fd = child

        def check():
            for parent, name, child in chain:
                s = os.fstat(child)
                if (s.st_uid not in (0, sync_uid) or s.st_mode & 0o022
                        or not os.path.samestat(s, os.stat(name, dir_fd=parent, follow_symlinks=False))):
                    raise ValueError("unsafe snapshot ancestry")
            s = os.fstat(fd)
            if s.st_uid != sync_uid or stat.S_IMODE(s.st_mode) != 0o2710 or not valid_id(s.st_gid):
                raise ValueError("unsafe snapshot directory")
            if writing:
                no_acl(fd, directory=True)
            return s.st_gid

        gid = check()
        yield fd, gid
        if check() != gid:
            raise ValueError("snapshot directory changed")


def check_leaf(info, uid, gid):
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o440
            or info.st_nlink != 1 or (info.st_uid, info.st_gid) != (uid, gid)):
        raise ValueError("unsafe snapshot file")
