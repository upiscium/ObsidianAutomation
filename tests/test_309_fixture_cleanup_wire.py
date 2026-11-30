"""Synthetic HTTP effects only. Real Sync/Observer UIDs in the dedicated, guarded container."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

import pytest

from fixture_309_delete_dav import SyntheticDeleteDAV
from test_309_publication_fence_wire import _install, _setup
from test_309_sync_predelete_wire import _line
from test_321_handoff_uids import OBS, SYNC, _acl, _guard
from test_validation_rejection_cleanup_attestation import CASE, JOB
from obsidian_automation import human_projection as projection, pre_review_job as jobs
from obsidian_automation import rejection_fixture_cleanup as effect
from obsidian_automation.artifact_lifecycle import ArtifactLifecycleError
from obsidian_automation.rejection_fixture_dav import FixtureEndpoint
from obsidian_automation.rejection_generation_guard import GenerationGuardError, guard_bytes, guard_name
from obsidian_automation.rejection_observer_current import PreflightKey, RecheckRefused, answer_current_check
from obsidian_automation.validation_rejection_cleanup import STAGES, _target

PATHS = tuple(_target(CASE, s) for s in STAGES)
CANARIES = {f"04-AI/50-Review/{CASE}.md": b"# human review\n",
            _target("c"*64, "input"): b"# other generation\n", "11-Knowledge/Other.md": b"# user note\n"}
SCHED = 10014


def _role(uid, root, digest, port, instance, action, address, intent):
    assert os.getresuid() == os.getresgid() == (uid,) * 3 and not os.getgroups()
    caps = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    assert int(caps["CapEff"], 16) == int(caps["CapPrm"], 16) == 0
    if uid == SCHED:
        try:
            print(jobs.regenerate_job(root, intent)["generation_id"])
        except GenerationGuardError as exc:
            print(str(exc))
        return
    key = PreflightKey(JOB, CASE, digest)
    roles = dict(observer_uid=OBS, sync_uid=SYNC)
    if uid == OBS:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(address)
            _acl(Path(address), f"u:{SYNC}:rw-")
            listener.listen(1)
            listener.settimeout(10)
            print("READY", flush=True)
            channel, _ = listener.accept()
            with channel:
                try:
                    answer_current_check(channel, root, key, phase="fixture_intent" if action == "prepare"
                                         else "fixture_delete_step", **roles)
                except RecheckRefused as exc:
                    if exc.code != "current_reply_invalid":  # peer refused before sending challenge
                        raise
        return
    assert uid == SYNC
    with pytest.raises(PermissionError):
        (root / jobs.ORCHESTRATION_STAGE / jobs.DB_NAME).read_bytes()
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
        channel.connect(address)
        kwargs = dict(current_channel=channel, **roles)
        endpoint = FixtureEndpoint(port, instance)
        if action == "crash_before_send":
            effect.RejectionFixtureDAV._conditional_delete = lambda *a, **kw: os._exit(78)
        if action == "crash_after_send":
            effect.record_reply = lambda *a, **kw: os._exit(79)
        if action == "crash_after_reply":
            effect.record_absent = lambda *a, **kw: os._exit(80)
        if action.startswith("fail_sync_"):
            slot = action.removeprefix("fail_sync_")
            assert slot in ("start", "reply", "settled")
            parent = root / projection.RESULT_STAGE
            visible = parent / f"{CASE}.delete-0-1-{slot}-v1.json"
            fsync = os.fsync
            def fail_dir_sync(fd):
                if os.path.samestat(os.fstat(fd), parent.stat()) and visible.exists():
                    raise OSError("injected visible slot directory fsync failure")
                fsync(fd)
            os.fsync = fail_dir_sync
        try:
            if action == "prepare":
                record = effect.prepare_fixture_cleanup(root, key, endpoint, **kwargs)
                out = {"status": "prepared", "intent": record.sha256}
            else:
                out = asdict(effect.run_fixture_cleanup_step(root, key, endpoint, expected_intent_sha256=intent, **kwargs))
        except RecheckRefused as exc:
            out = {"status": exc.code, "stage": exc.stage}
        except ArtifactLifecycleError as exc:
            out = {"status": type(exc).__name__, "message": str(exc)}
        print(json.dumps(out), flush=True)


@contextmanager
def _process(uid, args):
    with subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), str(uid), *args],
            user=uid, group=uid, extra_groups=[], cwd="/work/src-tree", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={"PATH": "/opt/qa/bin:/usr/bin:/bin", "HOME": "/nonexistent",
                 "PYTHONPATH": "/work/src-tree/src", "PYTHONDONTWRITEBYTECODE": "1"}, bufsize=0) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=12)


class Run:
    def __init__(self, root, digest, dav):
        self.root, self.digest, self.dav = root, digest, dav
        self.number, self.intent = 0, "-"
        self.history = []

    def __call__(self, action="step", *, rc=0, expected=None):
        start = len(self.dav.calls)
        self.number += 1
        args = [str(self.root), self.digest, str(self.dav.port), self.dav.instance, action,
                str(self.root.parent / f"channel/op{self.number}"), expected or self.intent]
        with _process(OBS, args) as observer:
            assert _line(observer) == "READY"
            with _process(SYNC, args) as sync:
                out, err = sync.communicate(timeout=15)
                assert sync.returncode == rc, err[-1800:]
            _, err = observer.communicate(timeout=12)
            assert observer.returncode == 0, err[-1800:]
        if rc:
            self.history.append((action, start, len(self.dav.calls), f"exit_{rc}"))
            return
        data = json.loads(out)
        self.history.append((action, start, len(self.dav.calls), data["status"]))
        if data["status"] == "prepared":
            self.intent = data["intent"]
        return data

    def deletes(self):
        return [(p, tag, result) for method, p, tag, result in self.dav.calls if method == "DELETE"]

    def regenerate(self, job=JOB):
        # Only the fixture Scheduler needs DB/journal write access. It has
        # neither a provider endpoint/credential nor the Sync result directory.
        args = [str(self.root), self.digest, "1", "-", "regenerate", "-", job]
        with _process(SCHED, args) as scheduler:
            out, err = scheduler.communicate(timeout=12)
            assert scheduler.returncode == 0, err[-1800:]
            return out.decode().strip()


def _enroll_guard(root, job):
    path = root / guard_name(job)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o400), "wb") as f:
        f.write(guard_bytes(job))
    _acl(path, f"u:{SYNC}:r--,u:{SCHED}:r--,g::---,m::r--,o::---")


@contextmanager
def scenario(*, fence=True, guard=True, prepare=True):
    _guard()
    with tempfile.TemporaryDirectory(prefix="oa309-del-", dir="/tmp") as d:
        root, digest = _setup(Path(d))
        if guard:
            _enroll_guard(root, JOB)
        rows = [projection.parse_request(f.read_bytes())
                for f in (root / projection.REQUEST_STAGE).glob("*/*.projection.json")]
        originals = {r.target_path: r.content.encode() for r in rows}
        assert set(originals) == set(PATHS)
        with SyntheticDeleteDAV({**originals, **CANARIES}) as dav:
            if fence:
                assert _install(root, digest, dav.port) == "fenced"
            run = Run(root, digest, dav)
            if prepare:
                assert run("prepare")["status"] == "prepared"
                assert dav.calls == [("GET", p, None, 200) for p in PATHS]
            yield run
            assert all(dav.files.get(p) == b for p, b in CANARIES.items())
            assert all(p in PATHS and m in {"GET", "DELETE"} for m, p, _, _ in dav.calls)
            assert all(tag == '"r1"' for _, tag, _ in run.deletes())
            assert (root / "vault/marker").read_bytes() == b"untouched fixture"
            print("DAV_TRACE " + json.dumps({
                "test": os.environ["PYTEST_CURRENT_TEST"].split("::")[-1].split(" (")[0],
                "processes": run.history, "wire": dav.calls,
                "remaining": {p: sha256(body).hexdigest() for p, body in sorted(dav.files.items())},
            }, separators=(",", ":")))


def test_normal_one_generation_only_then_read_only_replay():
    with scenario() as run:
        for i, stage in enumerate(STAGES):
            before = len(run.dav.calls)
            assert run() == {"status": "absent_after_ack", "stage": stage,
                             "absent_after_ack": i + 1, "absent_after_uncertain": 0}
            calls = run.dav.calls[before:]
            assert calls[:4] == [("GET", p, None, 404 if j < i else 200) for j, p in enumerate(PATHS)]
            assert calls[4:] == [("GET", PATHS[i], None, 200), ("DELETE", PATHS[i], '"r1"', 204),
                                 ("GET", PATHS[i], None, 404)]
        before = len(run.dav.calls)
        assert run() == {"status": "all_absent_observed", "stage": None, "absent_after_ack": 4, "absent_after_uncertain": 0}
        assert run.dav.calls[before:] == [("GET", p, None, 404) for p in PATHS]
        assert run.dav.files == CANARIES and len(run.deletes()) == 4
        print("control: guarded DELETE=4 in order; post-DELETE GET 404=4; final replay GET=4 DELETE=0; canaries=3")


@pytest.mark.parametrize("stage", STAGES)
def test_if_match_race_preserves_hand_edit_and_stops(stage):
    with scenario() as run:
        for _ in STAGES[:STAGES.index(stage)]:
            assert run()["status"] == "absent_after_ack"
        target = _target(CASE, stage)
        run.dav.before_delete = lambda srv, p: srv.edit(p, b"human edit") if p == target else None
        assert run() == {"status": "if_match_failed", "stage": stage}
        before = run.deletes()
        assert before == [(p, '"r1"', 204) for p in PATHS[:STAGES.index(stage)]] + [(target, '"r1"', 412)]
        assert run() == {"status": "if_match_failed", "stage": stage}
        assert run.deletes() == before and run.dav.files[target] == b"human edit"
        assert all(p in run.dav.files for p in PATHS[STAGES.index(stage):])
        print(f"stage={stage} conditional DELETE=412; earlier settled={len(before)-1}; edit retained; replay DELETE=0")


@pytest.mark.parametrize(("fault", "first", "absent"), [
    ("lost_after", "response_unknown", True), ("lost_before", "response_unknown", False),
    (500, "remote_http_500", False), (404, "remote_http_404", False),
])
def test_disconnect_or_error_reconciles_before_any_resend(fault, first, absent):
    with scenario() as run:
        assert run()["stage"] == "input"  # a real partial completion, not a fresh empty fixture
        run.dav.fault_next("DELETE", PATHS[1], fault)
        assert run() == {"status": first, "stage": "context"}
        n = len(run.dav.calls)
        result = run()  # a new Sync process, no in-memory flags
        tail = run.dav.calls[n:]
        assert tail[:4] == [("GET", p, None, 404 if p == PATHS[0] or (absent and p == PATHS[1]) else 200)
                            for p in PATHS]
        if absent:
            assert result == {"status": "absent_after_uncertain", "stage": "context",
                              "absent_after_ack": 1, "absent_after_uncertain": 1}
            assert tail[4:] == [("GET", PATHS[1], None, 404)]
        else:
            assert result["status"] == "absent_after_ack"
            assert tail[4:] == [("GET", PATHS[1], None, 200), ("DELETE", PATHS[1], '"r1"', 204),
                                ("GET", PATHS[1], None, 404)]
        for stage in ("generation", "validation"):
            assert run()["stage"] == stage
        terminal = run()
        assert terminal["absent_after_ack"] == 4-int(absent) and terminal["absent_after_uncertain"] == int(absent)
        print(f"partial_context={fault} fresh_context_GET={404 if absent else 200} "
              f"context_resend={0 if absent else 1} ack_plus_absence={terminal['absent_after_ack']} "
              f"absent_after_uncertain={terminal['absent_after_uncertain']}")


@pytest.mark.parametrize(("action", "rc", "resent", "settled"), [
    ("crash_after_send", 79, 0, "absent_after_uncertain"), ("crash_before_send", 78, 1, "absent_after_ack"),
    ("crash_after_reply", 80, 0, "absent_after_ack"),
])
def test_process_exit_around_effect(action, rc, resent, settled):
    with scenario() as run:
        run(action, rc=rc)
        before, count = len(run.dav.calls), len(run.deletes())
        result = run()
        assert result["status"] == settled and result["stage"] == "input"
        assert run.dav.calls[before][0:2] == ("GET", PATHS[0])
        assert len(run.deletes())-count == resent and len(run.deletes()) == 1
        print(f"{action} exit={rc}: restart first=GET settlement={settled} additional_DELETE={resent}")


@pytest.mark.parametrize("change", ["changed_bytes_same_tag", "restored_bytes_new_tag", "generation_advanced",
                                    "newer_after_partial", "earlier_reappeared", "missing_before_start",
                                    "lost_then_edited", "wrong_intent", "blocked_regeneration"])
def test_refusals_and_generation_pin(change):
    with scenario() as run:
        dav = run.dav
        if change == "blocked_regeneration":
            from test_pre_review_job import _parsed_recipe
            ctx = next((run.root / "05-Context").glob("*.context.json")).name.split(".")[0]
            other = jobs.submit_job(run.root, context_sha256=ctx, recipe=_parsed_recipe())
            attempt = jobs.start_attempt(run.root, other["generation_id"], "generation")
            jobs.complete_attempt(run.root, attempt["attempt_id"], outcome="blocked", reason_code="fixture_blocked")
            _enroll_guard(run.root, other["job_id"])
            for p, grant in ((run.root.parent, "--x"), (run.root, "--x"),
                             (run.root/jobs.ORCHESTRATION_STAGE, "rwx"),
                             (run.root/jobs.ORCHESTRATION_STAGE/"recipes", "--x"),
                             (run.root/jobs.ORCHESTRATION_STAGE/jobs.DB_NAME, "rw-")):
                _acl(p, f"u:{SCHED}:{grant}")
            held = []
            def while_comparing(server, path):
                assert run.regenerate() == "generation_busy"
                unrelated = run.regenerate(other["job_id"])
                assert len(unrelated) == 64 and unrelated != other["generation_id"]
                held.append(path)
            dav.before_delete = while_comparing
            assert run()["status"] == "absent_after_ack" and held == [PATHS[0]]
            successor = run.regenerate()
            assert len(successor) == 64 and successor != CASE
            result = run()
            assert result["status"] == "generation_changed" and len(run.deletes()) == 1
            print("at server CAS: same job regeneration busy, other job advanced; after release same job advanced, next DELETE=0")
            return
        if change in ("newer_after_partial", "earlier_reappeared"):
            assert run()["status"] == "absent_after_ack"
        if change in ("generation_advanced", "newer_after_partial"):
            jobs.regenerate_job(run.root, JOB)
        if change == "earlier_reappeared":
            dav.edit(PATHS[0], b"external new note")
        if change == "lost_then_edited":
            dav.fault_next("DELETE", PATHS[0], "lost_after")
            assert run()["status"] == "response_unknown"
            assert PATHS[0] not in dav.files
            dav.edit(PATHS[0], b"human recreated after disconnect")
        if change == "missing_before_start":
            dav.fault_next("GET", PATHS[0], 404)
        if change == "changed_bytes_same_tag":
            dav.edit(PATHS[3], b"different", same_tag=True)
        if change == "restored_bytes_new_tag":
            original = dav.files[PATHS[3]]
            dav.edit(PATHS[3], b"edit")
            dav.edit(PATHS[3], original)
            first = run.intent
            assert run("prepare")["intent"] == first  # must not refresh validators even if bytes match
        expected = {"changed_bytes_same_tag":"content_changed", "restored_bytes_new_tag":"etag_changed",
                    "generation_advanced":"generation_changed", "newer_after_partial":"generation_changed",
                    "earlier_reappeared":"target_reappeared", "missing_before_start":"unexpected_absence",
                    "lost_then_edited":"content_changed", "wrong_intent":"intent_mismatch"}[change]
        snapshot, count = dav.files, len(run.deletes())
        result = run(expected="0"*64 if change=="wrong_intent" else None)
        assert result["status"] == expected and len(run.deletes()) == count and dav.files == snapshot
        if change == "changed_bytes_same_tag":
            # A positive, contradictory observation doesn't get erased by a
            # restore or a new process, even with the original fixture ETag.
            req = next(projection.parse_request(p.read_bytes())
                       for p in (run.root/projection.REQUEST_STAGE/"validator").glob("*.projection.json"))
            dav.edit(PATHS[3], req.content.encode(), same_tag=True)
            n = len(dav.calls)
            assert run()["status"] == "content_changed" and len(dav.calls) == n
        print(f"case={change} status={expected} additional_DELETE=0 remaining bytes unchanged")


@pytest.mark.parametrize(("fault","code"), [(409, "remote_conflict"), (202, "remote_http_202"),
                                            ("ack_without_effect", "ack_not_absent")])
def test_nonfinal_replies_are_not_success_or_auto_retry(fault, code):
    with scenario() as run:
        run.dav.fault_next("DELETE", PATHS[0], fault)
        assert run()["status"] == code
        assert run()["status"] == code and len(run.deletes()) == 1 and all(p in run.dav.files for p in PATHS)


def test_attempt_budget_survives_restart():
    with scenario() as run:
        for _ in range(2):
            run.dav.fault_next("DELETE", PATHS[0], "lost_before")
            assert run()["status"] == "response_unknown"
        assert run()["status"] == "retry_exhausted" and len(run.deletes()) == 2
        assert all(p in run.dav.files for p in PATHS)


def test_lost_post_delete_readback_uses_ack_without_resending():
    with scenario() as run:
        run.dav.before_delete = lambda dav, path: dav.fault_next("GET", path, 500)
        assert run() == {"status": "dav_unavailable", "stage": "input"}
        assert run.dav.calls[-2:] == [("DELETE", PATHS[0], '"r1"', 204), ("GET", PATHS[0], None, 500)]
        pos = len(run.dav.calls)
        assert run()["status"] == "absent_after_ack"
        assert len(run.deletes()) == 1 and run.dav.calls[pos] == ("GET", PATHS[0], None, 404)
        print("DELETE=204 readback=500; restart GET=404 -> absent_after_ack, resend=0")


def test_reassigned_fixture_endpoint_and_required_reconnect_refused():
    with scenario() as run:
        dav = run.dav
        dav.close_on_get = True
        assert run() == {"status":"fixture_connection_not_pinned", "stage":"input"} and not run.deletes()
        dav.close_on_get = False
        enrolled = dav.instance
        dav.instance = "a"*64 if enrolled != "a"*64 else "b"*64
        # Replaying the same journal against a different server incarnation
        # is refused locally even at the identical port and with identical bodies.
        count = len(dav.calls)
        assert run()["status"] == "JournalError" and len(dav.calls) == count
        assert not run.deletes()
        print("peer required reconnect: DELETE=0; new fixture instance at same port: additional DAV=0")


@pytest.mark.parametrize("boundary", ["start", "reply", "settled"])
def test_failed_durability_ack_does_not_advance_to_next_target(boundary):
    with scenario() as run:
        # The worker simulates directory-fsync failure AFTER the immutable
        # link/readback. Visibility does not mean the write was acknowledged.
        assert run("fail_sync_" + boundary)["status"] == "JournalError"
        sent = len(run.deletes())
        assert sent == int(boundary != "start")
        assert not any(p != PATHS[0] for p, _, _ in run.deletes())
        pos = len(run.dav.calls)
        answer = run()
        # On replay the gate re-fsyncs the parent before consuming visible
        # slots. Already settled Input is verified absent, never deleted again.
        assert answer["stage"] == ("context" if boundary == "settled" else "input")
        assert run.dav.calls[pos][0:2] == ("GET", PATHS[0])
        assert [p for p, _, _ in run.deletes()].count(PATHS[0]) == 1
        print(f"dir_fsync_failure={boundary} first_step_DELETE={sent}; restarted Input total DELETE=1")


@pytest.mark.parametrize("missing", ["fence", "guard", "intent"])
def test_no_implicit_enrollment_or_intent(missing):
    with scenario(fence=missing!="fence", guard=missing!="guard", prepare=False) as run:
        result = run(expected="e"*64)
        assert result["status"] == {"fence":"PublicationFenceError", "guard":"GenerationGuardError",
                                    "intent":"intent_mismatch"}[missing] and not run.dav.calls


if __name__ == "__main__":
    _role(int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), *sys.argv[5:])
