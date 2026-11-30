"""Project the real private slot formats, including bounded/incomplete inventory. No transport."""
import fcntl
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

import test_validation_rejection_cleanup_attestation as source
from obsidian_automation import rejection_cleanup_snapshot as export
from obsidian_automation.artifact_lifecycle import _canonical_json_bytes
from obsidian_automation.human_projection import RESULT_STAGE
from obsidian_automation.rejection_delete_journal import (
    DeleteIntent, record_absent, record_hold, record_reply, record_start, save_intent,
)
from obsidian_automation.rejection_fixture_dav import FixtureEndpoint
from obsidian_automation.rejection_observer_current import PreflightKey
from obsidian_automation.rejection_observer_record import prepare_observer_preflight
from obsidian_automation.rejection_publication_fence import _commit, publication_gate
from obsidian_automation.validation_rejection_cleanup import STAGES


def add_journal(root, generation, configure):
    with tempfile.TemporaryDirectory() as scratch, patch.object(source, "CASE", generation):
        other, _ = source._state(Path(scratch))
        proof = prepare_observer_preflight(other, job_id=source.JOB, generation_id=generation)
    with publication_gate(root) as directory:
        _commit(directory, proof)
        key = PreflightKey(source.JOB, generation, proof.sha256)
        intent = DeleteIntent(key, FixtureEndpoint(12345, "9"*64), tuple((s, '"fixture-secret-tag"') for s in STAGES))
        save_intent(directory, intent)
        configure(directory, intent)


def add_settled_control(root, generation):
    def all_settled(fd, intent):
        for stage in STAGES:
            record_start(fd, intent, stage, 1)
            record_reply(fd, intent, stage, 1, 204)
            record_absent(fd, intent, stage, 1, "absent_after_ack")
    add_journal(root, generation, all_settled)


def parse(root):
    return json.loads(export._snapshot(root))


@pytest.fixture
def root(tmp_path):
    (tmp_path / RESULT_STAGE).mkdir()
    return tmp_path


def test_scan_progress_hold_and_absence_are_distinct_observations(root):
    def partial(fd, intent):
        record_start(fd, intent, "input", 1)
        record_reply(fd, intent, "input", 1, "unknown")
        record_absent(fd, intent, "input", 1, "absent_after_uncertain")
        record_start(fd, intent, "context", 1)
        record_reply(fd, intent, "context", 1, 500)
        record_start(fd, intent, "context", 2)  # no durable reply
        record_hold(fd, intent, "validation", "content_changed")
    add_journal(root, "c"*64, partial)
    add_settled_control(root, "1"*64)
    raw = export._snapshot(root)
    assert not any(b in raw for b in (b"12345", b"fixture-secret-tag", b"04-AI", b"endpoint",
                                      b"proof_sha256", b"job_id", b"9"*64))
    obs = json.loads(raw)
    assert obs["coverage"] == "complete"
    assert [c["generation_id"] for c in obs["cases"]] == ["1"*64, "c"*64]
    settled, partial = (c["targets"] for c in obs["cases"])
    assert all(t["settled"] == "absent_after_ack" for t in settled)
    assert partial[0]["settled"] == "absent_after_uncertain"
    assert partial[1] == dict(stage="context", attempt=2, reply=None, settled=None, hold=None)
    assert partial[3]["hold"] == "content_changed"


@pytest.mark.parametrize("problem", ["orphan", "foreign-slot", "unsupported-slot", "wrong-key", "mode", "link"])
def test_damaged_generation_never_blanks_verified_other_generation(root, problem):
    gen = "2"*64
    add_settled_control(root, "1"*64)
    d = root / RESULT_STAGE
    if problem == "orphan":
        (d/(gen+".delete-0-1-start-v1.json")).touch(mode=0o400)
    else:
        add_settled_control(root, gen)
        path = d/(gen+".delete-1-1-reply-v1.json")
        if problem == "unsupported-slot":
            (d/(gen+".delete-1-1-future-v2.json")).touch(mode=0o400)
        elif problem == "mode":
            path.chmod(0o640)
        elif problem == "link":
            os.link(path, d/"another-name")
        else:
            path = path if problem == "foreign-slot" else d/(gen+".delete-intent-v1.json")
            value = json.loads(path.read_bytes())
            value["intent_sha256" if problem == "foreign-slot" else "proof_sha256"] = "3"*64
            path.rename(path.with_suffix(".saved"))
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o400), "wb") as f:
                f.write(_canonical_json_bytes(value))
            # Don't leave a second journal-looking name in the observed directory.
            path.with_suffix(".saved").rename(root/"retained-original")
    snap = parse(root)
    assert snap["coverage"] == "partial"
    assert len(snap["cases"]) == 2 and snap["cases"][0]["targets"][3]["settled"] == "absent_after_ack"
    assert snap["cases"][1] == {"generation_id": gen, "targets": None}


def test_inventory_limits_busy_and_missing_source_do_not_report_zero_incidents(root, monkeypatch):
    d = root / RESULT_STAGE
    assert parse(root)["coverage"] == "complete"  # actual empty inventory only
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert parse(root)["coverage"] == "unknown"
    finally:
        os.close(fd)
    assert parse(root/"missing")["coverage"] == "unknown"
    for i in range(33):
        (d / (f"{i:064x}" + ".delete-intent-v1.json")).touch(mode=0o400)
    s = parse(root)
    assert s["coverage"] == "partial" and len(s["cases"]) == 32
    monkeypatch.setattr(export,"MAX_ENTRIES",32)
    s = parse(root)
    assert s["coverage"] == "unknown" and not s["cases"]
