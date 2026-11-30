"""Bounded, identity-checked fixed-file reads and atomic updates."""
from __future__ import annotations

import fcntl
import os
import secrets
import stat
from typing import Callable


def same_identity(a: os.stat_result, b: os.stat_result) -> bool:
    return all(getattr(a, key) == getattr(b, key) for key in
               ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns",
                "st_mode", "st_uid", "st_gid", "st_nlink"))


def read_bytes(dirfd: int, name: str, uid: int, gid: int | None, max_size: int) -> bytes | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                     dir_fd=dirfd)
    except FileNotFoundError:
        return None
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != uid or
                (gid is not None and before.st_gid != gid) or
                stat.S_IMODE(before.st_mode) != 0o640 or before.st_nlink != 1 or
                not 1 <= before.st_size <= max_size):
            raise OSError("unsafe fixed status file")
        data = bytearray()
        while len(data) <= max_size:
            chunk = os.read(fd, max_size + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        try:
            path_stat = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise OSError("fixed status changed while reading") from exc
        if (len(data) != before.st_size or not same_identity(before, after) or
                not same_identity(after, path_stat)):
            raise OSError("fixed status changed while reading")
        return bytes(data)
    finally:
        os.close(fd)


def update_bytes(dirfd: int, name: str, uid: int, gid: int | None, max_size: int,
                 transform: Callable[[bytes | None], bytes | None]) -> None:
    fcntl.flock(dirfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            old_stat = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            old_stat = None
        previous = read_bytes(dirfd, name, uid, gid, max_size)
        payload = transform(previous)
        if payload is None:
            return
        if type(payload) is not bytes or not 1 <= len(payload) <= max_size:
            raise ValueError("fixed status payload size invalid")
        temp = ".fixed-status-" + secrets.token_hex(16)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW |
                     os.O_CLOEXEC, 0o640, dir_fd=dirfd)
        try:
            os.fchmod(fd, 0o640)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(fd)
            final = os.fstat(fd)
            path = os.stat(temp, dir_fd=dirfd, follow_symlinks=False)
            if (not stat.S_ISREG(final.st_mode) or final.st_uid != uid or
                    (gid is not None and final.st_gid != gid) or
                    final.st_nlink != 1 or stat.S_IMODE(final.st_mode) != 0o640 or
                    final.st_size != len(payload) or not same_identity(final, path)):
                raise OSError("temporary fixed status changed")
            try:
                current = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            except FileNotFoundError:
                current = None
            if ((old_stat is None) != (current is None) or
                    (old_stat is not None and not same_identity(old_stat, current))):
                raise OSError("fixed status destination changed")
            os.replace(temp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
            os.fsync(dirfd)
        finally:
            os.close(fd)
            try:
                os.unlink(temp, dir_fd=dirfd)
            except FileNotFoundError:
                pass
    finally:
        fcntl.flock(dirfd, fcntl.LOCK_UN)
