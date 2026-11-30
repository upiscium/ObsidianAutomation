"""Private, pinned Git credential reader for publication pushes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path


CORE_URL = "https://github.com/upiscium/ObsidianCore.git"
_HOST = "github.com"
_PATH = "upiscium/ObsidianCore.git"


class ProfileError(ValueError):
    """A profile could not be safely read or did not match its pin."""

    def __init__(self):
        super().__init__("invalid credential profile")


@dataclass(frozen=True, repr=False)
class WriterProfile:
    username: str = field(repr=False)
    token: str = field(repr=False)
    fingerprint: str = field(repr=False)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def read_profile(directory: Path) -> WriterProfile:
    try:
        if (not isinstance(directory, Path) or not directory.is_absolute()
                or directory.resolve(strict=True) != directory):
            raise ValueError()
        before = os.lstat(directory)
        if (not stat.S_ISDIR(before.st_mode) or before.st_uid != os.geteuid()
                or stat.S_IMODE(before.st_mode) != 0o700):
            raise ValueError()
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            current = os.fstat(dfd)
            if (current.st_dev, current.st_ino, current.st_uid,
                    stat.S_IMODE(current.st_mode)) != (
                    before.st_dev, before.st_ino, before.st_uid, 0o700):
                raise ValueError()
            fd = os.open("github-write.json", os.O_RDONLY | os.O_NOFOLLOW |
                         os.O_NONBLOCK, dir_fd=dfd)
            try:
                first = os.fstat(fd)
                if (not stat.S_ISREG(first.st_mode) or first.st_uid != os.geteuid()
                        or stat.S_IMODE(first.st_mode) not in (0o400, 0o600)
                        or first.st_nlink != 1 or first.st_size > 4096):
                    raise ValueError()
                chunks, remaining = [], 4097
                while remaining:
                    chunk = os.read(fd, remaining)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                raw = b"".join(chunks)
                after = os.fstat(fd)
                if (len(raw) > 4096 or len(raw) != first.st_size
                        or (first.st_dev, first.st_ino, first.st_size,
                            first.st_mtime_ns, first.st_ctime_ns) !=
                        (after.st_dev, after.st_ino, after.st_size,
                         after.st_mtime_ns, after.st_ctime_ns)):
                    raise ValueError()
            finally:
                os.close(fd)
        finally:
            os.close(dfd)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
        if type(data) is not dict or set(data) != {
                "version", "endpoint", "ref", "username", "token"}:
            raise ValueError()
        if (type(data["version"]) is not int or data["version"] != 1
                or type(data["endpoint"]) is not str or data["endpoint"] != CORE_URL
                or type(data["ref"]) is not str or data["ref"] != "refs/heads/main"):
            raise ValueError()
        username, token = data["username"], data["token"]
        if (type(username) is not str or not username or not username.isascii()
                or any(ord(c) < 33 or ord(c) > 126 or c == ":" for c in username)
                or type(token) is not str or not token or not token.isascii()
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise ValueError()
        return WriterProfile(username, token, hashlib.sha256(raw).hexdigest())
    except Exception:
        raise ProfileError() from None


def _credential_input(raw):
    if len(raw) > 4096 or not raw.endswith(b"\n") or b"\r" in raw:
        raise ValueError()
    lines = (raw[:-2] if raw.endswith(b"\n\n") else raw[:-1]).decode("ascii")
    fields = {}
    for line in lines.split("\n"):
        if not line or "=" not in line:
            raise ValueError()
        key, value = line.split("=", 1)
        if key in ("wwwauth[]", "capability[]") and all(
                32 <= ord(c) <= 126 for c in value):
            continue
        if key not in ("protocol", "host", "path", "username") or key in fields:
            raise ValueError()
        if any(ord(c) < 33 or ord(c) > 126 for c in value):
            raise ValueError()
        fields[key] = value
    if (fields.get("protocol") != "https" or fields.get("host") != _HOST
            or fields.get("path") != _PATH):
        raise ValueError()
    return fields.get("username")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in ("get", "store", "erase"):
        return 1
    if argv[0] != "get":
        return 0
    try:
        directory = Path(os.environ["OA511_WRITE_DIR"])
        fingerprint = os.environ["OA511_WRITE_FINGERPRINT"]
        if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise ValueError()
        profile = read_profile(directory)
        if profile.fingerprint != fingerprint:
            raise ValueError()
        requested_user = _credential_input(sys.stdin.buffer.read(4097))
        if requested_user is not None and requested_user != profile.username:
            raise ValueError()
        sys.stdout.write(f"username={profile.username}\npassword={profile.token}\n\n")
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
