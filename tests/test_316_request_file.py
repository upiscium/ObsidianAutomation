from datetime import datetime, timezone
import fcntl
import os
from types import SimpleNamespace

import pytest

from obsidian_automation import github_status_request_file as store
from obsidian_automation.github_status_request_history import RequestEvent


@pytest.fixture
def location(tmp_path, monkeypatch):
    uid, gid = os.getuid(), os.getgid()
    monkeypatch.setattr(store, "_identity", lambda: (uid, gid))
    monkeypatch.setattr(store, "_open_directory",
                        lambda _uid, _gid: os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY))
    return tmp_path, uid, gid


def event(at=None):
    at = at or datetime.now(timezone.utc)
    return RequestEvent("a" * 64, "b" * 32, at, at, "started")


def test_request_file_round_trip(location):
    path, uid, gid = location
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        store._record_at(fd, uid, gid, event())
    finally:
        os.close(fd)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        history = store._read_request_at(fd, uid, gid)
    finally:
        os.close(fd)
    assert history.latest.kind == "started"
    st = (path / store._LEAF).stat()
    assert st.st_uid == uid and st.st_gid == gid and st.st_nlink == 1
    assert st.st_mode & 0o777 == 0o640


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "mode", "gid", "oversize"])
def test_request_reader_rejects_unsafe_file(location, kind):
    path, uid, gid = location
    target = path / store._LEAF
    if kind == "symlink":
        target.symlink_to("missing")
    else:
        target.write_bytes(b"x" * (32769 if kind == "oversize" else 1))
        target.chmod(0o600 if kind == "mode" else 0o640)
        if kind == "hardlink":
            os.link(target, path / "alias")
        if kind == "gid":
            gid += 1
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(OSError):
            store._read_request_at(fd, uid, gid)
    finally:
        os.close(fd)


def test_identity_uses_named_passwd_and_group(monkeypatch):
    monkeypatch.setattr(store.pwd, "getpwnam",
                        lambda name: SimpleNamespace(pw_uid=4321) if name == "obsidian-github-writer"
                        else pytest.fail("unexpected passwd lookup"))
    monkeypatch.setattr(store.grp, "getgrnam",
                        lambda name: SimpleNamespace(gr_gid=8765) if name == "obsidian-github-pipeline"
                        else pytest.fail("unexpected group lookup"))
    assert store._identity() == (4321, 8765)


def test_request_lock_is_nonblocking(location):
    path, uid, gid = location
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    other = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            store._record_at(fd, uid, gid, event())
    finally:
        os.close(fd)
        os.close(other)
