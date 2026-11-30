from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from obsidian_automation.artifact_lifecycle import _canonical_json_bytes, sha256_bytes
from obsidian_automation.human_projection import REQUEST_STAGE, STAGE_FOLDERS, build_request, parse_request
from obsidian_automation.rejection_observer_record import prepare_observer_preflight
from obsidian_automation.rejection_publication_fence import (
    PublicationFenceError,
    _commit,
    publication_gate,
    suppression_reason,
)
from obsidian_automation.validation_rejection_cleanup import STAGES
from test_validation_rejection_cleanup_attestation import CASE, JOB, _state


def _proof(root: Path):
    return prepare_observer_preflight(root, job_id=JOB, generation_id=CASE)


def _requests(root: Path):
    result = {}
    for role in (root / REQUEST_STAGE).iterdir():
        for path in role.glob("*.projection.json"):
            request = parse_request(path.read_bytes())
            if request.case_id == CASE:
                result[request.stage] = (path.name.removesuffix(".projection.json"), request)
    assert set(result) == set(STAGES)
    return result


def _install(root: Path, proof) -> Path:
    with publication_gate(root) as fd:
        _commit(fd, proof)
    return root / "17-Human-Projection-Result" / f"{CASE}.rejected-publication-fence-v1.json"


def test_exact_four_stages_only_for_addressed_generation(tmp_path: Path) -> None:
    root, _ = _state(tmp_path)
    proof = _proof(root)
    requests = _requests(root)
    path = _install(root, proof)
    assert path.stat().st_mode & 0o777 == 0o400
    assert path.stat().st_uid == os.geteuid()
    assert json.loads(path.read_bytes()) == {
        "record_version": 1, "kind": "no_republish_rejected_generation",
        "preflight_sha256": proof.sha256, "preflight": json.loads(proof.to_json_bytes()),
    }
    with publication_gate(root) as fd:
        for digest, request in requests.values():
            assert suppression_reason(fd, digest, request) == "suppressed"
            alternate = replace(request, created_at="2026-11-01T00:00:00Z")
            other_digest = sha256_bytes(alternate.to_json_bytes())
            assert other_digest != digest and alternate.target_path == request.target_path
            assert suppression_reason(fd, other_digest, alternate) == "conflict"
        for stage in STAGE_FOLDERS:
            for other_case in ([CASE, "c" * 64] if stage not in STAGES else ["c" * 64]):
                other = build_request(case_id=other_case, stage=stage, source_kind="fixture",
                                      source_sha256="d" * 64, content="# Fixture\n")
                assert suppression_reason(fd, sha256_bytes(other.to_json_bytes()), other) is None


def test_commit_is_no_replace_and_replay_preserves_inode_bytes_and_mtime(tmp_path: Path) -> None:
    root, _ = _state(tmp_path)
    proof = _proof(root)
    path = _install(root, proof)
    before = path.stat()
    data = path.read_bytes()
    _install(root, proof)
    with publication_gate(root) as fd, pytest.raises(PublicationFenceError, match="conflicting"):
        _commit(fd, replace(proof, recipe_sha256="2" * 64))
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns, path.read_bytes()) == (
        before.st_ino, before.st_mtime_ns, data,
    )


@pytest.mark.parametrize("damage", ["malformed", "wrong_digest", "wrong_generation", "hardlink", "symlink",
                                   "oversized", "noncanonical", "unsafe_mode"])
def test_unsafe_fence_fails_closed_only_for_addressed_generation(
    tmp_path: Path, damage: str,
) -> None:
    root, _ = _state(tmp_path)
    proof = _proof(root)
    path = _install(root, proof)
    data = path.read_bytes()
    if damage == "hardlink":
        os.link(path, tmp_path / "second-name")
    elif damage == "symlink":
        original = path.rename(tmp_path / "original-fence")
        path.symlink_to(original)
    elif damage == "unsafe_mode":
        path.chmod(0o600)
    else:
        # Don't try to write to a real 0400 marker (including in this
        # non-root fixture). Install the deliberately damaged test inode.
        path.rename(tmp_path / "original-fence")
        if damage == "wrong_digest":
            value = json.loads(data)
            value["preflight_sha256"] = "0" * 64
            data = _canonical_json_bytes(value)
        elif damage == "wrong_generation":
            value = json.loads(data)
            value["preflight"]["generation_id"] = "c" * 64
            value["preflight_sha256"] = sha256_bytes(_canonical_json_bytes(value["preflight"]))
            data = _canonical_json_bytes(value)
        elif damage == "malformed":
            data = b'{"invalid":true}'
        elif damage == "oversized":
            data = b"x" * 65536
        else:
            data += b"\n"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400), "wb") as f:
            f.write(data)
    request = next(iter(_requests(root).values()))[1]
    with publication_gate(root) as fd:
        assert suppression_reason(fd, "0" * 64, request) == "unverified"
        other = build_request(case_id="c" * 64, stage=request.stage, source_kind=request.source_kind,
                              source_sha256=request.source_sha256, content=request.content)
        assert suppression_reason(fd, sha256_bytes(other.to_json_bytes()), other) is None


@pytest.mark.parametrize("receipt_damage", ["changed_timestamp", "conflict", "bad_json", "fifo"])
def test_original_receipt_cannot_change_a_fenced_scope_to_success(tmp_path, receipt_damage):
    root, _ = _state(tmp_path)
    marker = _install(root, _proof(root))
    digest, request = _requests(root)["validation"]
    receipt = marker.parent / f"{digest}.projection-result.json"
    original = receipt.rename(tmp_path / "original-receipt")
    if receipt_damage == "fifo":
        os.mkfifo(receipt, 0o600)
    elif receipt_damage == "bad_json":
        receipt.write_bytes(b"broken\n")
    else:
        value = json.loads(original.read_bytes())
        if receipt_damage == "conflict":
            value["result"] = "conflict"
        else:
            value["completed_at"] = "2026-11-01T12:00:00Z"  # still a well-formed 'created' for the same body
        receipt.write_bytes(_canonical_json_bytes(value))
    with publication_gate(root) as fd:
        reason = suppression_reason(fd, digest, request)
        assert reason == ("unverified" if receipt_damage == "fifo" else "conflict")


def test_parent_fsync_failure_after_link_is_not_success_and_replay_repairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _ = _state(tmp_path)
    proof = _proof(root)
    real_fsync = os.fsync
    calls = []
    with publication_gate(root) as fd:
        def fail_parent_once(target: int) -> None:
            calls.append("dir" if target == fd else "file")
            if calls == ["file", "dir"]:
                raise OSError("injected parent fsync failure")
            real_fsync(target)

        monkeypatch.setattr(os, "fsync", fail_parent_once)
        with pytest.raises(OSError, match="injected"):
            _commit(fd, proof)
        assert calls == ["file", "dir"]
        _commit(fd, proof)
        assert calls == ["file", "dir", "file", "dir"]


def test_unsafe_result_namespace_is_not_treated_as_an_empty_generation(tmp_path):
    root, _ = _state(tmp_path)
    directory = root / "17-Human-Projection-Result"
    directory.chmod(0o770)  # a writable owning group, not the single named Sync writer ACL
    with pytest.raises(PublicationFenceError, match="nonexclusive"):
        with publication_gate(root):
            pytest.fail("unsafe namespace accepted")
