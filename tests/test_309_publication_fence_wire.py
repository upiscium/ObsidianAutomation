"""Remapped role UIDs, real processes, actual projection publisher, synthetic DAV only."""
from __future__ import annotations

import fcntl
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

import pytest

from fixture_309_republish_dav import SyntheticPublicationDAV
from test_309_sync_predelete_wire import _line
from test_321_handoff_uids import OBS, SYNC, _acl, _as, _fixture, _guard
from test_validation_rejection_cleanup_attestation import CASE, JOB
from obsidian_automation import human_projection as projection
from obsidian_automation import pre_review_job as jobs
from obsidian_automation.context_bundle import load_context_bundle
from obsidian_automation.generation_artifact import load_generation_record
from obsidian_automation.rejection_observer_current import PreflightKey, RecheckRefused, answer_current_check
from obsidian_automation.rejection_publication_fence import PublicationFenceError, install_publication_fence
from obsidian_automation.validation_rejection_cleanup import STAGES


def _setup(base):
    root, _ = _fixture(base)
    digest = _as(OBS, root, "store")
    requests = root / projection.REQUEST_STAGE
    results = root / projection.RESULT_STAGE
    _acl(results, f"u:{SYNC}:rwx")
    for p in [requests, *(requests / role for role in projection.ROLE_NAMES)]:
        _acl(p, f"u:{SYNC}:r-x")
    for p in [*requests.glob("*/*.projection.json"), *results.glob("*.projection-result.json")]:
        _acl(p, f"u:{SYNC}:r--")
    _acl(root / "24-Locks", f"u:{SYNC}:--x")
    _acl(root / "24-Locks/canonical-io.lock", f"u:{SYNC}:rw-")
    rendezvous = base / "channel"
    rendezvous.mkdir(mode=0o700)
    os.chown(rendezvous, OBS, OBS)
    _acl(rendezvous, f"u:{SYNC}:--x")
    return root, digest


def _role(uid, root, digest, port, command):
    assert os.getresuid() == os.getresgid() == (uid,) * 3 and os.getgroups() == []
    status = dict(x.split(":", 1) for x in Path("/proc/self/status").read_text().splitlines())
    assert int(status["CapEff"], 16) == int(status["CapPrm"], 16) == 0 and int(status["NoNewPrivs"]) == 1
    addr = str(root.parent / "channel/socket")
    key = PreflightKey(JOB, CASE, digest)
    roles = dict(observer_uid=OBS, sync_uid=SYNC)
    if uid == OBS:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
            server.bind(addr)
            _acl(Path(addr), f"u:{SYNC}:rw-")
            server.listen(1)
            server.settimeout(10)
            print("READY", flush=True)
            chan, _ = server.accept()
            with chan:
                answer_current_check(chan, root, key, phase="publication_fence", **roles)
        return
    assert uid == SYNC
    with pytest.raises(PermissionError):
        (root / jobs.ORCHESTRATION_STAGE / jobs.DB_NAME).read_bytes()
    kwargs = dict(ai_root=root, base_url=f"http://127.0.0.1:{port}/dav", allow_http=True,
                  username="fixture", password="unused", timeout=5)
    if command == "batch":
        print(json.dumps(projection.run_projection_sync(**kwargs)), flush=True)
    elif command == "single-input":
        for path in (root / projection.REQUEST_STAGE / "reader").glob("*.projection.json"):
            req = projection.parse_request(path.read_bytes())
            if req.case_id == CASE and req.stage == "input":
                result = projection.apply_request(path.name.removesuffix(".projection.json"), req, **kwargs)
                print(result.to_json_bytes().decode("utf-8").strip(), flush=True)
                return
        pytest.fail("missing single-request fixture")
    elif command == "single":
        for path in sorted((root / projection.REQUEST_STAGE).glob("*/*.projection.json")):
            request = projection.parse_request(path.read_bytes())
            with pytest.raises(projection.HumanProjectionSuppressed) as stopped:
                projection.apply_request(path.name.split(".")[0], request, **kwargs)
            assert stopped.value.reason == "suppressed"
        print("no individual replay", flush=True)
    else:
        if command == "contended":
            directory = os.open(root / projection.RESULT_STAGE, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(directory)
            print("BUSY", flush=True)
        if command in ("before-link", "after-link"):
            link = os.link

            def stop(*args, **kw):
                if command == "after-link":
                    link(*args, **kw)
                    os._exit(82)
                os._exit(81)
            os.link = stop
        offline = command in {"already", "already-fsync-failure", "wrong-key", "missing-original"}
        if command in {"fsync-failure", "already-fsync-failure"}:
            fsync = os.fsync
            def fail_result_dir(fd):
                if os.path.samestat(os.fstat(fd), (root / projection.RESULT_STAGE).stat()):
                    raise OSError("injected result directory fsync failure")
                fsync(fd)
            os.fsync = fail_result_dir
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as chan:
            if not offline:
                chan.connect(addr)
            if command == "wrong-key":
                with pytest.raises(PublicationFenceError, match="different evidence"):
                    install_publication_fence(root, key, current_channel=chan, **roles)
                print("existing record refused", flush=True)
                return
            if command in {"fsync-failure", "already-fsync-failure"}:
                with pytest.raises(OSError, match="injected result directory fsync failure"):
                    install_publication_fence(root, key, current_channel=chan, **roles)
                print("fsync failed, not acknowledged", flush=True)
                return
            try:
                result = install_publication_fence(root, key, current_channel=chan, **roles)
            except RecheckRefused as exc:
                result = exc.code
            print(result, flush=True)


@contextmanager
def _proc(uid, root, digest, port, command):
    with subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).resolve()), str(uid), str(root), digest, str(port), command],
        user=uid, group=uid, extra_groups=[], cwd="/work/src-tree", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={"PATH": "/opt/qa/bin:/usr/bin:/bin", "HOME": "/nonexistent", "PYTHONPATH": "/work/src-tree/src",
             "PYTHONDONTWRITEBYTECODE": "1"}, bufsize=0,
    ) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=12)


def _finish(proc, rc=0):
    out, err = proc.communicate(timeout=15)
    assert proc.returncode == rc, err[-1800:]
    return out.decode().strip()


def _sync(root, digest, port, command):
    with _proc(SYNC, root, digest, port, command) as proc:
        return _finish(proc)


def _install(root, digest, port, command="install", rc=0):
    with _proc(OBS, root, digest, port, "answer") as obs:
        assert _line(obs) == "READY"
        with _proc(SYNC, root, digest, port, command) as installer:
            result = _finish(installer, rc)
        _finish(obs)
    return result


def _replay_inputs(root):
    old = {}
    for p in (root / projection.REQUEST_STAGE).glob("*/*.projection.json"):
        request = projection.parse_request(p.read_bytes())
        old[request.stage] = request
    assert set(old) == set(STAGES)
    # The absence of remote targets and publication success receipts makes
    # the fence, not an old no-op success path, responsible for zero PUTs.
    saved = root.parent / "held-receipts"
    saved.mkdir()
    for p in (root / projection.RESULT_STAGE).glob("*.projection-result.json"):
        p.rename(saved / p.name)
    assert len(list(saved.iterdir())) == 4
    return old


def _successor(root, old):
    gen = jobs.regenerate_job(root, JOB)["generation_id"]
    selection = old["input"].source_sha256
    data = json.loads((root / jobs.ORCHESTRATION_STAGE / "input-selections" / f"{selection}.selection.json").read_bytes())
    ctx = load_context_bundle(root, old["context"].source_sha256)
    projection.emit_input_projection(root, case_id=gen, selection_sha256=selection,
        selection_policy=data["selection_policy"], objective_policy=data["objective_policy"],
        epoch=data["epoch"], cycle=data["cycle"], selected=data["selected"], created_at=ctx.created_at)
    projection.emit_context_projection(root, case_id=gen, context_sha256=old["context"].source_sha256, context=ctx)
    gsha = old["generation"].source_sha256
    proposal = load_generation_record(root, gsha).proposal_sha256
    attempt = jobs.start_attempt(root, gen, "generation")
    jobs.complete_attempt(root, attempt["attempt_id"], outcome="succeeded",
                          output={"generation_sha256": gsha, "proposal_sha256": proposal})
    projection.emit_generation_projection(root, case_id=gen, generation_sha256=gsha, proposal_sha256=proposal)
    attempt = jobs.start_attempt(root, gen, "validation")
    jobs.complete_attempt(root, attempt["attempt_id"], outcome="deterministic_reject", reason_code="validation_rejected")
    projection.emit_validation_projection(root, case_id=gen, proposal_sha256=proposal)
    return gen


def _identity(path):
    s = path.stat()
    return s.st_ino, s.st_mtime_ns, path.read_bytes()


def _verified_creates(dav, root, requests):
    """Check the real wire log, complete server bytes AND final private receipt for each name."""
    expected = {req.target_path: (digest, req) for digest, req in requests}
    puts = [(p, cond, status) for method, p, cond, status in dav.calls if method == "PUT"]
    gets = [(p, cond, status) for method, p, cond, status in dav.calls if method == "GET"]
    assert sorted(puts) == sorted((p, "*", 201) for p in expected)
    assert sorted(gets) == sorted((p, None, 200) for p in expected)
    assert dav.files == {p: req.content.encode("utf-8") for p, (_, req) in expected.items()}
    receipts = []
    for path in (root / projection.RESULT_STAGE).glob("*.projection-result.json"):
        result = projection.parse_result(path.read_bytes())
        assert path.name == result.request_sha256 + ".projection-result.json"
        digest, req = expected[result.target_path]
        assert (result.request_sha256, result.content_sha256, result.result) == (digest, req.content_sha256, "created")
        receipts.append(result.target_path)
    assert sorted(receipts) == sorted(expected)
    for p in expected:
        assert [method for method, path, *_ in dav.calls if path == p] == ["PUT", "GET"]
    assert all(method in {"PUT", "GET", "MKCOL", "PROPFIND"} for method, *_ in dav.calls)
    return len(puts), len(gets)


@pytest.mark.parametrize("installation", ["normal", "after-link", "fsync-failure"])
def test_replay_old_generation_and_publish_successor(installation):
    _guard()
    with tempfile.TemporaryDirectory(prefix="oa309-replay-", dir="/tmp") as d, SyntheticPublicationDAV() as dav:
        root, digest = _setup(Path(d))
        marker = root / projection.RESULT_STAGE / f"{CASE}.rejected-publication-fence-v1.json"
        if installation == "after-link":
            assert _install(root, digest, dav.port, "after-link", rc=82) == ""
        elif installation == "fsync-failure":
            assert _install(root, digest, dav.port, "fsync-failure") == "fsync failed, not acknowledged"
        else:
            assert _install(root, digest, dav.port) == "fenced"
        stable = _identity(marker)
        old = _replay_inputs(root)
        assert not dav.files and not list(marker.parent.glob("*.projection-result.json"))
        # Do not reinstall or recover the fence before restarting the
        # publisher. Only the visible record survives; the Observer has exited.
        for _ in range(2):
            stats = json.loads(_sync(root, digest, dav.port, "batch"))
            assert (stats["suppressed"], stats["created"], stats["processed"]) == (4, 0, 0)
        assert _sync(root, digest, dav.port, "single") == "no individual replay"
        assert not dav.calls and not list(marker.parent.glob("*.projection-result.json"))
        if installation == "fsync-failure":
            assert _sync(root, digest, dav.port, "already-fsync-failure") == "fsync failed, not acknowledged"
        assert _sync(root, "1" * 64, dav.port, "wrong-key") == "existing record refused"
        # Exact historical replay may confirm durability without issuing new
        # currentness evidence. It cannot adopt a different record.
        assert _sync(root, digest, dav.port, "already") == "already_fenced" and _identity(marker) == stable
        gen = _successor(root, old)
        successor = []
        for f in (root / projection.REQUEST_STAGE).glob("*/*.projection.json"):
            req = projection.parse_request(f.read_bytes())
            if req.case_id == gen:
                assert req.target_path != old[req.stage].target_path
                successor.append((f.name.removesuffix(".projection.json"), req))
                _acl(f, f"u:{SYNC}:r--")
        assert len(successor) == 4 and {req.stage for _, req in successor} == set(STAGES)
        stats = json.loads(_sync(root, digest, dav.port, "batch"))
        assert stats["status"] == "completed" and stats["created"] == 4 and stats["suppressed"] == 4
        assert not stats["fence_conflicts"] and not stats["fence_unverified"]
        puts, readbacks = _verified_creates(dav, root, successor)
        assert not any(path.endswith(f"/{CASE}.md") for _, path, *_ in dav.calls)
        n = len(dav.calls)
        again = json.loads(_sync(root, digest, dav.port, "batch"))
        assert again["suppressed"] == 4 and again["processed"] == 0 and len(dav.calls) == n
        assert _identity(marker) == stable
        print(f"installation={installation} A_receipts=0 A_restarts=2 A_single_process=1 A_DAV=0 A_PUT=0 "
              f"B_same_job=True B_guarded_PUT={puts} B_readback={readbacks} B_receipts={len(successor)} "
              f"joint_restart_extra_DAV={len(dav.calls) - n} DELETE=0")


@pytest.mark.parametrize("problem", ["changed_request", "changed_receipt", "damaged_fence"])
def test_conflict_is_visible_without_blocking_unrelated_publication(problem):
    _guard()
    with tempfile.TemporaryDirectory(prefix="oa309-scope-", dir="/tmp") as d, SyntheticPublicationDAV() as dav:
        base = Path(d)
        root, digest = _setup(base)
        assert _install(root, digest, dav.port) == "fenced"
        old = _replay_inputs(root)
        directory = root / projection.RESULT_STAGE
        restored = None
        if problem == "changed_request":
            req = old["input"]
            alternate = projection.build_request(case_id=CASE, stage="input", source_kind=req.source_kind,
                source_sha256=req.source_sha256, content=req.content + "\nother candidate", created_at=req.created_at)
            _, path = projection.store_request(root, role="reader", request=alternate)
            _acl(path, f"u:{SYNC}:r--")
        elif problem == "changed_receipt":
            sha = sha256(old["input"].to_json_bytes()).hexdigest()
            p = base / "held-receipts" / f"{sha}.projection-result.json"
            receipt = json.loads(p.read_bytes())
            receipt["completed_at"] = "2026-11-01T00:00:00Z"
            damaged_bytes = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
            assert damaged_bytes != p.read_bytes()
            restored = directory / p.name
            restored.write_bytes(damaged_bytes)
            _acl(restored, f"u:{SYNC}:r--")
        else:
            marker = directory / f"{CASE}.rejected-publication-fence-v1.json"
            marker.rename(base / "retained-original-fence")
            with os.fdopen(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o400), "wb") as f:
                os.fchown(f.fileno(), SYNC, SYNC)
                f.write(b"invalid record")
        allowed = []
        for case, stage, role in (("c" * 64, "input", "reader"), (CASE, "review", "evaluator"),
                                  (CASE, "completed", "executor")):
            req = projection.build_request(case_id=case, stage=stage, source_kind="fixture",
                                           source_sha256="2" * 64, content=f"# Scope control: {stage}\n")
            sha, path = projection.store_request(root, role=role, request=req)
            _acl(path, f"u:{SYNC}:r--")
            allowed.append((sha, req))
        stats = json.loads(_sync(root, digest, dav.port, "batch"))
        assert stats["status"] == "blocked" and stats["processed"] == stats["created"] == len(allowed)
        assert stats["already_matching"] == 0
        if problem == "damaged_fence":
            assert (stats["suppressed"], stats["fence_conflicts"], stats["fence_unverified"]) == (0, 0, 4)
        else:
            n = 3 if problem == "changed_receipt" else 4
            assert (stats["suppressed"], stats["fence_conflicts"], stats["fence_unverified"]) == (n, 1, 0)
        if restored is not None:
            assert restored.read_bytes() == damaged_bytes  # publisher didn't replace with a success
            restored.rename(base / "verified-damaged-receipt")
        puts, _ = _verified_creates(dav, root, allowed)
        assert all(path not in {req.target_path for req in old.values()} for _, path, *_ in dav.calls)
        print(f"problem={problem} status={stats['status']} conflicts={stats['fence_conflicts']} "
              f"unverified={stats['fence_unverified']} A_fenced_paths_PUT=0 unrelated_guarded_PUT={puts} DELETE=0")


@pytest.mark.parametrize("same_target", [True, False], ids=["same-original-PUT", "other-review-PUT"])
def test_earlier_publication_drains_before_fence(same_target):
    _guard()
    with tempfile.TemporaryDirectory(prefix="oa309-drain-", dir="/tmp") as d, SyntheticPublicationDAV() as dav:
        root, digest = _setup(Path(d))
        if same_target:
            target = f"04-AI/00-Input/{CASE}.md"
        else:
            unrelated = projection.build_request(case_id="c" * 64, stage="review", source_kind="evaluation_record",
                                                 source_sha256="e" * 64, content="fixture review")
            _, path = projection.store_request(root, role="evaluator", request=unrelated)
            _acl(path, f"u:{SYNC}:r--")
            target = unrelated.target_path
        entered, release = threading.Event(), threading.Event()
        def hold_put(_path):
            entered.set()
            assert release.wait(10)
        dav.after_put = hold_put
        marker = root / projection.RESULT_STAGE / f"{CASE}.rejected-publication-fence-v1.json"
        with _proc(SYNC, root, digest, dav.port, "single-input" if same_target else "batch") as publisher:
            assert entered.wait(8)
            try:
                with _proc(OBS, root, digest, dav.port, "answer") as obs:
                    assert _line(obs) == "READY"
                    with _proc(SYNC, root, digest, dav.port, "contended") as installer:
                        assert _line(installer) == "BUSY" and not marker.exists()
                        release.set()
                        result = json.loads(_finish(publisher))
                        if same_target:
                            assert result["result"] == "created" and result["target_path"] == target
                        else:
                            assert result["created"] == 1
                        assert _finish(installer) == "fenced"
                    _finish(obs)
            finally:
                release.set()
        assert marker.is_file() and [p for m, p, *_ in dav.calls if m == "PUT"] == [target]
        n = len(dav.calls)
        if same_target:
            assert _sync(root, digest, dav.port, "single") == "no individual replay"
        else:
            assert json.loads(_sync(root, digest, dav.port, "batch"))["suppressed"] == 4
        assert len(dav.calls) == n
        print(f"inflight={'original' if same_target else 'other_review'} real_PUT_before_fence=1 "
              "install_gate=BUSY replay_after_fence_DAV=0")


@pytest.mark.parametrize("scenario", ["stale", "before-link", "missing-original"])
def test_no_record_from_stale_proof_or_interrupted_anonymous_file(scenario):
    _guard()
    with tempfile.TemporaryDirectory(prefix="oa309-unarmed-", dir="/tmp") as d, SyntheticPublicationDAV() as dav:
        root, digest = _setup(Path(d))
        if scenario == "missing-original":
            receipt = next((root / projection.RESULT_STAGE).glob("*.projection-result.json"))
            receipt.rename(root.parent / "missing-during-install")
        before = set((root / projection.RESULT_STAGE).iterdir())
        if scenario == "stale":
            jobs.regenerate_job(root, JOB)
            assert _install(root, digest, dav.port) == "generation_changed"
        elif scenario == "before-link":
            assert _install(root, digest, dav.port, "before-link", rc=81) == ""
        else:
            assert _sync(root, digest, dav.port, "missing-original") == "publication_unverified"
        assert set((root / projection.RESULT_STAGE).iterdir()) == before and not dav.calls
        print(f"scenario={scenario}: installed=0 DAV=0")


if __name__ == "__main__":
    _role(int(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), sys.argv[5])
