from datetime import datetime, timedelta, timezone
from dataclasses import replace
import fcntl
import json
import os

import pytest

from obsidian_automation.github_publication_status import PublicationHistory, RefCheck, valid_history
from obsidian_automation.github_publication_status_file import _read_at, _record_at
from obsidian_automation import github_publication_status_file as store


@pytest.fixture
def directory(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield fd, os.getuid()
    finally:
        os.close(fd)


def event(at, outcome="matched", candidate="a" * 40):
    return RefCheck(observed_at=at, candidate=candidate, outcome=outcome)


def test_valid_history_requires_positive_verified_event():
    now = datetime.now(timezone.utc)
    verified = event(now - timedelta(seconds=2))
    history = PublicationHistory(latest=event(now, "unavailable"), last_verified=verified)
    assert valid_history(history, now=now)
    assert not valid_history(PublicationHistory(latest=event(now, "unavailable"),
                                               last_verified=event(now, "no_change")), now=now)


def test_valid_history_rejects_future_and_naive_times():
    now = datetime.now(timezone.utc)
    for at in (now + timedelta(seconds=1), now.replace(tzinfo=None)):
        check = event(at)
        assert not valid_history(PublicationHistory(check, check), now=now)


def test_file_round_trip_and_preserves_verified_after_negative(directory, tmp_path):
    fd, uid = directory
    leaf = tmp_path / store._LEAF
    first = event(datetime.now(timezone.utc) - timedelta(seconds=1))
    _record_at(fd, uid, first)
    inode = leaf.stat().st_ino
    _record_at(fd, uid, first)
    assert inode == leaf.stat().st_ino
    second = event(datetime.now(timezone.utc), "ref_mismatch", "b"*40)
    _record_at(fd, uid, second)
    for bad in (first, replace(second, outcome="matched")):
        with pytest.raises(ValueError):
            _record_at(fd, uid, bad)
    assert _read_at(fd,uid) == PublicationHistory(second,first)


@pytest.mark.parametrize("unsafe", ["symlink","hardlink","oversize","fifo","writable","empty"])
def test_read_write_reject_unsafe_file(directory,tmp_path,unsafe):
    leaf = tmp_path/store._LEAF
    if unsafe == "fifo":
        os.mkfifo(leaf, 0o640)
    elif unsafe == "symlink":
        leaf.symlink_to("missing")
    else:
        leaf.write_bytes(b"X"*(4097 if unsafe=="oversize" else 0 if unsafe=="empty" else 1))
        leaf.chmod(0o660 if unsafe=="writable" else 0o640)
        if unsafe == "hardlink":
            os.link(leaf,tmp_path/"alias")
    with pytest.raises(OSError):
        _read_at(*directory)
    with pytest.raises(OSError):
        _record_at(*directory,event(datetime.now(timezone.utc)))
    assert not list(tmp_path.glob(".publication-*"))


@pytest.mark.parametrize("variant", ["spaces","duplicate","bool_version","extra","false_success","future","malformed"])
def test_invalid_receipt_is_not_overwritten(directory,tmp_path,variant):
    target = tmp_path/store._LEAF
    first = event(datetime.now(timezone.utc)-timedelta(seconds=3))
    raw = store._serialize(PublicationHistory(first,first))
    values = json.loads(raw)
    invalid = {
        "spaces":raw+b" ", "duplicate": raw.replace(b'"version":2',b'"version":2,"version":2'),
        "bool_version":raw.replace(b'"version":2',b'"version":true'),
        "extra":raw.replace(b'"version":2',b'"version":2,"secret":"private"'),
        "false_success":json.dumps({**values,"last_verified":None}).encode(),
        "future":raw.replace(first.observed_at.strftime("%Y").encode(),b"9999"),
        "malformed":b"["*1500,
    }
    target.write_bytes(invalid[variant])
    target.chmod(0o640)
    original = target.read_bytes()
    with pytest.raises(ValueError):
        _record_at(*directory,event(datetime.now(timezone.utc),"ref_mismatch","b"*40))
    assert target.read_bytes() == original


def test_reader_refuses_replacement_during_read_then_can_read_new_history(directory, tmp_path, monkeypatch):
    # A reader already has the old receipt open when the publisher atomically
    # installs the next legitimate receipt. Do not return either as that read.
    fd, uid = directory
    first = event(datetime.now(timezone.utc) - timedelta(seconds=2))
    second = replace(first, observed_at=first.observed_at+timedelta(seconds=1), outcome="unavailable")
    _record_at(fd, uid, first)
    expected = PublicationHistory(second, first)
    new = tmp_path / "next"
    new.write_bytes(store._serialize(expected))
    new.chmod(0o640)
    read = os.read

    def replace_after_first_read(leaf, count):
        chunk = read(leaf, count)
        if chunk:
            os.replace(new, tmp_path / store._LEAF)
        return chunk

    with monkeypatch.context() as mp:
        mp.setattr(store.os, "read", replace_after_first_read)
        with pytest.raises(OSError, match="changed while reading"):
            _read_at(fd, uid)
    assert _read_at(fd, uid) == expected


def test_production_uid_boundary_precedes_any_file_access(monkeypatch):
    def never_open(_uid):
        pytest.fail("must reject before looking up any file")
    monkeypatch.setattr(store, "_open_directory", never_open)
    monkeypatch.setattr(store, "_uid", lambda: 0)
    assert store.read_publication_history() is None
    with pytest.raises(PermissionError):
        store.record_ref_check(event(datetime.now(timezone.utc)))
    monkeypatch.setattr(store, "_uid", lambda: os.geteuid()+1)
    with pytest.raises(PermissionError):
        store.record_ref_check(event(datetime.now(timezone.utc)))


def test_busy_writer_cannot_erase_existing_history(directory,tmp_path):
    first = event(datetime.now(timezone.utc)-timedelta(seconds=1))
    _record_at(*directory,first)
    second_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(second_fd, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            _record_at(*directory,event(datetime.now(timezone.utc),"unavailable"))
        assert _read_at(*directory) == PublicationHistory(first,first)
    finally:
        os.close(second_fd)


def test_v1_historical_match_is_not_backfilled_as_advanced(directory, tmp_path):
    first = event(datetime.now(timezone.utc)-timedelta(seconds=2))
    raw = (b'{"last_verified":{"candidate":"' + b"a"*40 +
           b'","observed_at":"' + first.observed_at.isoformat(timespec="microseconds").replace("+00:00","Z").encode() +
           b'","outcome":"matched"},"latest":{"candidate":"' + b"a"*40 +
           b'","observed_at":"' + first.observed_at.isoformat(timespec="microseconds").replace("+00:00","Z").encode() +
           b'","outcome":"matched"},"version":1}\n')
    leaf = tmp_path / store._LEAF
    leaf.write_bytes(raw)
    leaf.chmod(0o640)
    history = _read_at(*directory)
    assert history.last_verified == first
    assert history.last_advanced is None
    later = event(datetime.now(timezone.utc), "unavailable", "b"*40)
    _record_at(*directory, later)
    assert _read_at(*directory).last_advanced is None
    assert json.loads(leaf.read_bytes())["version"] == 2


def test_advanced_requires_validated_private_run_and_is_preserved(directory):
    now = datetime.now(timezone.utc)
    first = RefCheck(now-timedelta(seconds=1), "a"*40, "matched", "1"*64, "verified_advance")
    _record_at(*directory, first)
    assert _read_at(*directory).last_advanced == first
    later = RefCheck(now, "a"*40, "matched_after_error", "2"*64, "unconfirmed")
    _record_at(*directory, later)
    assert _read_at(*directory).last_advanced == first


def test_rechecking_one_retained_dispatch_does_not_retimestamp_the_verified_update(directory):
    now = datetime.now(timezone.utc)
    first = RefCheck(now-timedelta(seconds=4), "a"*40, "matched", "1"*64, "verified_advance")
    _record_at(*directory, first)
    again = replace(first, observed_at=now)
    _record_at(*directory, again)
    assert _read_at(*directory) == PublicationHistory(again, again, first)
    for conflict in (replace(again, candidate="b"*40), replace(again, run_effect="already_present")):
        with pytest.raises(ValueError):
            _record_at(*directory, conflict)
    assert _read_at(*directory) == PublicationHistory(again, again, first)


@pytest.mark.parametrize("bad", ["v1_false_match","v1_future","v1_with_advance","v2_without_run","v2_after_error","v3"])
def test_canonical_but_unjustified_evidence_neither_read_nor_migrated(directory,tmp_path,bad):
    old = event(datetime.now(timezone.utc)-timedelta(seconds=1))
    record=json.loads(store._serialize(PublicationHistory(old,old),version=1))
    if bad=="v1_false_match": record["latest"]["outcome"]="unavailable"
    elif bad=="v1_future":
        for e in (record["latest"],record["last_verified"]): e["observed_at"]="9999-01-01T00:00:00.000000Z"
    elif bad=="v1_with_advance": record["last_advanced"]=record["latest"]
    elif bad=="v3": record["version"]=3
    else:
        record=json.loads(store._serialize(PublicationHistory(old,old)))
        for e in (record["latest"],record["last_verified"]):
            e["run_key"] = None if bad=="v2_without_run" else "1"*64
            e["outcome"] = "matched" if bad=="v2_without_run" else "matched_after_error"
            e["run_effect"]="verified_advance"
        record["last_advanced"]=record["latest"]
    path=tmp_path/store._LEAF
    raw=(json.dumps(record,sort_keys=True,separators=(",",":"))+"\n").encode()
    with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o640),"wb") as f:
        os.fchmod(f.fileno(),0o640)
        f.write(raw)
    with pytest.raises(ValueError): _read_at(*directory)
    with pytest.raises(ValueError): _record_at(*directory,event(datetime.now(timezone.utc)))
    assert path.read_bytes()==raw
