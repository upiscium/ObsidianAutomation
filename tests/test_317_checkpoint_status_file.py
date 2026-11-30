from datetime import datetime, timedelta, timezone
import json
import os

import pytest

from obsidian_automation import core_audit_status_file as handoff
from obsidian_automation.core_audit_observation import CoreCheckpointHistory


NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)


def event(at=NOW, relation="pending_descendant", checkpoint="a", source="b"):
    return CoreCheckpointHistory(at, checkpoint * 40, source * 40, relation)


@pytest.fixture
def status_dir(tmp_path):
    path = tmp_path / "private"
    path.mkdir(mode=0o700)
    fd = os.open(path, handoff._DIR)
    try:
        yield path, fd, os.geteuid()
    finally:
        os.close(fd)


def test_checkpoint_history_roundtrip_and_relation_replacement(status_dir):
    path, fd, uid = status_dir
    pending = event()
    handoff._write_history_at(fd, uid, pending)
    leaf = path / handoff._HISTORY_LEAF
    assert leaf.stat().st_mode & 0o777 in (0o600, 0o640)
    assert handoff._read_history_at(fd, uid) == pending
    later = event(NOW + timedelta(microseconds=1), "base_not_in_fetched_history")
    handoff._write_history_at(fd, uid, later)
    wire = json.loads(leaf.read_bytes())
    assert wire == {"version": 1, "kind": "checkpoint_history",
                    "observed_at": "2026-11-01T00:00:00.000001Z",
                    "checkpoint_commit": "a" * 40, "source_commit": "b" * 40,
                    "relation": "base_not_in_fetched_history"}
    assert handoff._read_history_at(fd, uid) == later


def test_history_replay_resyncs_without_rewrite_and_refuses_backwards(status_dir, monkeypatch):
    path, fd, uid = status_dir
    item = event()
    handoff._write_history_at(fd, uid, item)
    leaf = path / handoff._HISTORY_LEAF
    inode = leaf.stat().st_ino
    calls = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda target: calls.append(target))
    handoff._write_history_at(fd, uid, item)
    assert calls == [fd] and leaf.stat().st_ino == inode
    monkeypatch.setattr(os, "fsync", real_fsync)
    with pytest.raises(ValueError, match="not_newer"):
        handoff._write_history_at(fd, uid, event(NOW - timedelta(microseconds=1), "unverified"))
    assert leaf.stat().st_ino == inode


@pytest.mark.parametrize("mutation", ["extra", "duplicate", "timestamp", "version", "kind", "relation"])
def test_history_reader_rejects_malformed_or_wrong_schema(status_dir, mutation):
    path, fd, uid = status_dir
    data = handoff._encode_history(event())
    if mutation == "duplicate":
        data = data.replace(b'"version":1', b'"version":1,"version":1')
    else:
        record = json.loads(data)
        if mutation == "extra":
            record["private"] = "forbidden"
        elif mutation == "timestamp":
            record["observed_at"] = "2026-11-01T00:00:00Z"
        elif mutation == "version":
            record["version"] = 2
        elif mutation == "kind":
            record["kind"] = "policy_mismatch"
        else:
            record["relation"] = "other"
        data = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    leaf = path / handoff._HISTORY_LEAF
    with os.fdopen(os.open(leaf, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
        f.write(data)
    with pytest.raises((ValueError, TypeError, KeyError)):
        handoff._read_history_at(fd, uid)
    with pytest.raises((ValueError, TypeError, KeyError)):
        handoff._write_history_at(fd, uid, event())
