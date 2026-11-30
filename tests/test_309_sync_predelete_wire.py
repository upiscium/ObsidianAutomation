"""Real nonroot Sync + Observer and loopback DAV. Opt-in under the #321 disposable guard only."""
from __future__ import annotations

import json
import os
import selectors
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from fixture_309_recheck_dav import SyntheticRecheckDAV
from test_321_handoff_uids import OBS, SYNC, _acl, _as, _fixture, _guard
from test_validation_rejection_cleanup_attestation import CASE, JOB
from obsidian_automation import human_projection as projection
from obsidian_automation import pre_review_job as jobs
from obsidian_automation.rejection_observer_current import PreflightKey, RecheckRefused, answer_current_check
from obsidian_automation.rejection_sync_predelete import observe_at_handoff, recheck_before_delete
from obsidian_automation.validation_rejection_cleanup import ROLES, STAGES, _target


def _line(proc):
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ)
        if not sel.select(12):
            pytest.fail("fixture child did not reach its protocol boundary")
    line = proc.stdout.readline()
    assert line, f"fixture child exited before its protocol boundary: {proc.poll()}"
    return line.decode("utf-8").strip()


@contextmanager
def _child(uid, root, digest, port):
    with subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).resolve()), str(uid), str(root), digest, str(port)],
        user=uid, group=uid, extra_groups=[], cwd="/work/src-tree", stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        env={"PATH": "/opt/qa/bin:/usr/bin:/bin", "HOME": "/nonexistent",
             "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "/work/src-tree/src"},
    ) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)


def _role(uid, root, digest, port):
    assert os.getresuid() == os.getresgid() == (uid,) * 3 and not os.getgroups()
    key = PreflightKey(JOB, CASE, digest)
    ids = {"observer_uid": OBS, "sync_uid": SYNC}
    addr = str(root.parent / "observer-channel" / "check.sock")
    phases = ("capture_begin", "capture_end", "check_begin", "check_end")
    if uid == OBS:
        # Fixture rendezvous only: no service/IPC endpoint is installed by the implementation.
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(addr)
            _acl(Path(addr), f"u:{SYNC}:rw-,g::---,m::rw-,o::---")
            listener.listen(1)
            listener.settimeout(10)
            print("READY", flush=True)
            channel, _ = listener.accept()
            with channel:
                for phase in phases:
                    try:
                        answer_current_check(channel, root, key, phase=phase, **ids)
                    except RecheckRefused as exc:
                        # Sync closes early on a DAV or freshness refusal.
                        if exc.code != "current_reply_invalid":
                            raise
                        break
        return
    assert uid == SYNC
    with pytest.raises(PermissionError):
        (root / jobs.ORCHESTRATION_STAGE / jobs.DB_NAME).read_bytes()
    with pytest.raises(PermissionError):
        list((root / "00-Untrusted").iterdir())
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
        channel.connect(addr)
        kwargs = dict(current_channel=channel, fixture_port=port, **ids)
        try:
            baseline = observe_at_handoff(root, key, **kwargs)
            print("CAPTURED", flush=True)
            assert sys.stdin.readline() == "RECHECK\n"
            match = recheck_before_delete(root, key, baseline=baseline, **kwargs)
            assert match.stages == STAGES and match.key == key and not match.delete_authorized
            out = {"outcome": match.status, "stage": None}
        except RecheckRefused as exc:
            out = {"outcome": exc.code, "stage": exc.stage}
        print(json.dumps(out), flush=True)


_CASES = [
    ("control", None), ("generation_before_capture", None), ("generation_after_capture", None),
    ("generation_during_last_check", None), ("restore_bytes", "context"), ("changed_local_receipt", None),
    ("changed_same_tag", "validation"), ("earlier_edit_during_capture", "input"),
    *(("edited_before_capture", s) for s in STAGES),
    *(("edited_after_capture", s) for s in STAGES),
]


@pytest.mark.parametrize(("case", "edited_stage"), _CASES)
def test_all_four_before_any_effect(case, edited_stage):
    _guard()
    with tempfile.TemporaryDirectory(prefix="oa309-dav-check-", dir="/tmp") as d:
        base = Path(d)
        root, _ = _fixture(base)
        digest = _as(OBS, root, "store")  # complete v2 handoff, not a bare DTO
        originals = {}
        q = root / projection.REQUEST_STAGE
        r = root / projection.RESULT_STAGE
        # Sync already consumes these requests and owns their publication receipts.
        # Exact-file fixture grants, no SQLite or raw producer permissions for Sync.
        for p in [q, r, *(q / role for role in set(ROLES.values()))]:
            _acl(p, f"u:{SYNC}:--x")
        receipts = []
        for path in q.glob("*/*.projection.json"):
            req = projection.parse_request(path.read_bytes())
            originals[req.target_path] = req.content.encode("utf-8")
            result = r / (path.name.removesuffix(".projection.json") + ".projection-result.json")
            for f in (path, result):
                _acl(f, f"u:{SYNC}:r--")
            receipts.append(result)
        targets = [_target(CASE, s) for s in STAGES]
        assert set(originals) == set(targets) and len(receipts) == 4
        rendezvous = base / "observer-channel"
        rendezvous.mkdir(mode=0o700)
        os.chown(rendezvous, OBS, OBS)
        _acl(rendezvous, f"u:{SYNC}:--x")
        path = _target(CASE, edited_stage) if edited_stage else None
        modified = b"# Human edit in disposable DAV\n"
        capture_gets = None
        with SyntheticRecheckDAV(originals) as dav:
            if case == "generation_before_capture":
                jobs.regenerate_job(root, JOB)
            if case == "edited_before_capture":
                dav.edit(path, modified)
            if case == "earlier_edit_during_capture":
                def edit_earlier(server, count):
                    if count == 3:
                        server.edit(path, modified)
                dav.after_get = edit_earlier
            with _child(OBS, root, digest, dav.port) as obs:
                assert _line(obs) == "READY"
                with _child(SYNC, root, digest, dav.port) as sync:
                    line = _line(sync)
                    if case not in ("generation_before_capture", "edited_before_capture"):
                        assert line == "CAPTURED"
                        assert dav.calls == [("GET", p, None, 200) for p in targets]
                        capture_gets = len(dav.calls)
                        if case in ("edited_after_capture", "restore_bytes"):
                            dav.edit(path, modified)
                            if case == "restore_bytes":
                                dav.edit(path, originals[path])
                        if case == "changed_same_tag":
                            dav.edit(path, modified, violate_validator=True)
                        if case == "generation_after_capture":
                            jobs.regenerate_job(root, JOB)
                        if case == "generation_during_last_check":
                            def advance(_dav, count):
                                if count == 8:
                                    jobs.regenerate_job(root, JOB)
                            dav.after_get = advance
                        if case == "changed_local_receipt":
                            # Only the fixture's private file, not a Vault target.
                            receipts[0].write_bytes(b'{}\n')
                        sync.stdin.write(b"RECHECK\n")
                        sync.stdin.flush()
                        line = _line(sync)
                    result = json.loads(line)
                    assert sync.wait(timeout=12) == 0, sync.stderr.read()
                assert obs.wait(timeout=12) == 0, obs.stderr.read()
            in_check = capture_gets is not None
            calls = dav.calls[capture_gets:] if in_check else dav.calls
            deletes = sum(method == "DELETE" for method, *_ in dav.calls)
            assert deletes == 0 and all(method == "GET" for method, *_ in dav.calls)
            if case.startswith("generation_"):
                outcome, count = "generation_changed", (4 if case == "generation_during_last_check" else 0)
            elif case == "changed_local_receipt":
                outcome, count = "current_unverified", 0
            elif path is not None:
                outcome = "content_changed" if case in ("edited_before_capture", "changed_same_tag") else "etag_changed"
                count = targets.index(path) + 1
            else:
                outcome, count = "matched_read_only", 4
            assert result == {"outcome": outcome, "stage": edited_stage}
            assert len(calls) == count and [c[1] for c in calls] == targets[:count]
            assert [c[2] for c in calls] == (['"r1"'] * count if in_check else [None] * count)
            assert [c[3] for c in calls] == ([200] * (count-1) + [412] if outcome == "etag_changed" else [200] * count)
            assert {p: dav.contents(p) for p in targets} == {
                p: modified if p == path and case != "restore_bytes" else originals[p] for p in targets}
            print(f"case={case}:{edited_stage or '-'} result={outcome} "
                  f"capture_GET={capture_gets if in_check else len(calls)} "
                  f"recheck_GET={len(calls) if in_check else 0} DELETE={deletes} OBS={OBS} SYNC={SYNC}")


if __name__ == "__main__":
    _role(int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
