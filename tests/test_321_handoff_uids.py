"""Actual kernel custody test. Never provision roles or permissions on the host."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from hashlib import sha256
from pathlib import Path

import pytest

from test_validation_rejection_cleanup_attestation import CASE, JOB, _state
from obsidian_automation import pre_review_job as jobs
from obsidian_automation import rejection_observer_handoff as handoff
from obsidian_automation.human_projection import ROLE_NAMES
from obsidian_automation.production_io import ProductionIOError
from obsidian_automation.validation_rejection_cleanup import RejectionCleanupError, store_rejection_cleanup_attestation


OBS, SYNC, OUTSIDER = 10011, 10012, 10013


def _guard() -> None:
    if os.environ.get("OA321_DISPOSABLE_UIDS") != "1":
        pytest.skip("set OA321_DISPOSABLE_UIDS=1 only inside the dedicated disposable container")
    assert os.geteuid() == 0, "opt-in fixture requires container root"
    for kind in ("uid_map", "gid_map"):
        mapping = [list(map(int, line.split())) for line in Path("/proc/self", kind).read_text().splitlines()]
        assert any(i == 0 and outer > 0 for i, outer, _ in mapping), "rootless mapping required"
        assert all(any(i <= v < i + count for i, _, count in mapping) for v in (OBS, SYNC, OUTSIDER))
    assert set(os.listdir("/sys/class/net")) == {"lo"}, "only loopback may be present"
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    for mount in ("/tmp", "/work"):
        assert [line.split(" - ")[1].split()[0] for line in mounts if line.split()[4] == mount] == ["tmpfs"]
        assert not any(line.split()[4].startswith(mount + "/") for line in mounts), "no child bind mounts"
    assert os.statvfs("/").f_flag & os.ST_RDONLY
    assert Path(__file__).resolve().is_relative_to("/work/src-tree")


def _as(uid, root, operation, *args, exit_code=0):
    proc = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), str(uid), str(root), operation, *args],
        cwd="/work/src-tree", user=uid, group=uid, extra_groups=[], text=True, capture_output=True,
        timeout=20, env={"PATH": "/opt/qa/bin:/usr/bin:/bin", "HOME": "/nonexistent",
                         "PYTHONPATH": "/work/src-tree/src", "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert proc.returncode == exit_code, f"UID={uid} {operation}: {proc.stderr[-1500:]}"
    return proc.stdout.strip()


def _acl(path: Path, spec: str) -> None:
    subprocess.run(["/usr/bin/setfacl", "-m", spec, str(path)], check=True, timeout=5)


def _fixture(base):
    root, _ = _state(base)
    lock = root / "24-Locks" / "canonical-io.lock"
    lock.touch()
    (root / "vault").mkdir()
    (root / "vault" / "marker").write_bytes(b"untouched fixture")
    for p in [root, *root.rglob("*")]:
        assert not p.is_symlink()
        p.chmod(0o700 if p.is_dir() else 0o600)
    parent = root / "18-Rejection-Preflight"
    parent.mkdir(mode=0o700)
    leaf = parent / "observer"
    leaf.mkdir(mode=0o700)
    os.chown(leaf, OBS, OBS)
    scratch = base / "sync-scratch"
    scratch.mkdir(mode=0o700)
    os.chown(scratch, SYNC, SYNC)
    for p in (base, root, parent):
        _acl(p, f"u:{OBS}:--x,u:{SYNC}:--x,u:{OUTSIDER}:--x,g::---,o::---")
    _acl(leaf, f"u:{SYNC}:r-x,g::---,m::r-x,o::---")
    orch = root / jobs.ORCHESTRATION_STAGE
    req = root / "16-Human-Projection"
    for p in (orch, orch / "recipes", root / "24-Locks", req):
        _acl(p, f"u:{OBS}:--x")
    for f in (orch / jobs.DB_NAME, lock):
        _acl(f, f"u:{OBS}:r--")
    for src in (root / "00-Untrusted", root / "05-Context", root / "10-Validation",
                root / "17-Human-Projection-Result", orch / "input-selections", *[req / role for role in ROLE_NAMES]):
        _acl(src, f"u:{OBS}:r-x")
        for f in src.iterdir():
            assert f.is_file() and not f.is_symlink()
            _acl(f, f"u:{OBS}:r--")
    return root, leaf


def _role(uid, root, operation, *args):
    assert os.getresuid() == os.getresgid() == (uid, uid, uid) and os.getgroups() == []
    caps = dict(x.split(":", 1) for x in Path("/proc/self/status").read_text().splitlines())
    assert int(caps["CapEff"], 16) == int(caps["CapPrm"], 16) == 0 and int(caps["NoNewPrivs"]) == 1
    ids = {"job_id": JOB, "generation_id": CASE, "observer_uid": OBS, "sync_uid": SYNC}
    leaf = root / "18-Rejection-Preflight" / "observer"
    path = leaf / f"{JOB}.{CASE}.rejection-preflight-v2.json"
    db = root / jobs.ORCHESTRATION_STAGE / jobs.DB_NAME
    if operation == "legacy":
        with pytest.raises(ProductionIOError, match="cannot open"):
            store_rejection_cleanup_attestation(root, CASE)
        with pytest.raises(PermissionError):
            (root / "16-Human-Projection/validator/not-allowed").touch()
        with pytest.raises(PermissionError):
            os.close(os.open(db, os.O_RDWR))
        with pytest.raises(PermissionError):
            (root / "vault/marker").read_bytes()
        return "legacy writer refused"
    if operation in ("before-link", "after-link", "store", "stale-store"):
        if operation.endswith("-link"):
            link = os.link
            def stop(*a, **kw):
                if operation == "after-link":
                    link(*a, **kw)
                    os._exit(82)
                os._exit(81)
            os.link = stop
        if operation == "stale-store":
            with pytest.raises(RejectionCleanupError, match="no longer current"):
                handoff.store_observer_preflight(root, **ids)
            return "stale issuance refused"
        proof, stored_at = handoff.store_observer_preflight(root, **ids)
        assert stored_at == path
        return proof.sha256
    if operation in {"refuse-store", "refuse-read"}:
        with pytest.raises(RejectionCleanupError):
            if operation == "refuse-store":
                handoff.store_observer_preflight(root, **ids)
            else:
                handoff.read_observer_preflight(root, expected_sha256=args[0], **ids)
        return "refused"
    if operation == "outsider":
        with pytest.raises(PermissionError):
            path.read_bytes()
        return "outsider denied"
    generation, digest = args
    ids["generation_id"] = generation
    def read():
        return handoff.read_observer_preflight(root, expected_sha256=digest, **ids)
    if operation in {"wrong-generation", "missing", "wrong-digest"}:
        reason = {"wrong-generation": "job/generation mismatch", "missing": "missing",
                  "wrong-digest": "digest mismatch"}[operation]
        with pytest.raises(RejectionCleanupError, match=reason):
            read()
        return operation + " refused"
    assert operation in {"sync-read", "custody"}
    proof = read()
    assert (proof.job_id, proof.generation_id, proof.sha256) == (JOB, generation, digest)
    assert [t.stage for t in proof.attestation.targets] == ["input", "context", "generation", "validation"]
    if operation == "custody":
        with pytest.raises(PermissionError):
            db.read_bytes()
        with pytest.raises(PermissionError):
            list((root / "00-Untrusted").iterdir())
        candidate = root.parent / "sync-scratch" / "candidate"
        candidate.write_bytes(b"non-Vault scratch replacement")
        for attempt in (lambda: os.close(os.open(path, os.O_WRONLY)), path.unlink,
                        lambda: path.rename(leaf / "renamed"), lambda: path.chmod(0o660),
                        lambda: (leaf / "replacement").touch(exist_ok=False), lambda: os.replace(candidate, path)):
            with pytest.raises(PermissionError):
                attempt()
        assert path.read_bytes() == proof.to_json_bytes()
    return proof.sha256


def _identity(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_mtime_ns, path.read_bytes()


@pytest.mark.parametrize("stop_points", [False, True], ids=["normal", "crash-replay"])
def test_real_uid_handoff_and_generation_binding(stop_points):
    _guard()
    with tempfile.TemporaryDirectory(prefix="oa321-handoff-", dir="/tmp") as td:
        root, leaf = _fixture(Path(td))
        assert _as(OBS, root, "legacy") == "legacy writer refused"
        assert not list((root / "16-Human-Projection/validator").glob("*.rejected-validation-cleanup-attestation.json"))
        artifact = leaf / f"{JOB}.{CASE}.rejection-preflight-v2.json"
        linked = None
        if stop_points:
            _as(OBS, root, "before-link", exit_code=81)
            assert not list(leaf.iterdir())
            _as(OBS, root, "after-link", exit_code=82)
            assert list(leaf.iterdir()) == [artifact]
            linked = _identity(artifact)
        digest = _as(OBS, root, "store")
        before = _identity(artifact)
        assert linked is None or before == linked
        assert artifact.stat().st_uid == OBS and stat.S_IMODE(artifact.stat().st_mode) == 0o440
        acl = subprocess.check_output(["/usr/bin/getfacl", "-cpn", str(artifact)], text=True)
        assert acl.strip().splitlines() == ["user::r--", f"user:{SYNC}:r--", "group::---", "mask::r--", "other::---"]
        assert sha256(before[-1]).hexdigest() == _as(OBS, root, "store") == digest
        assert _as(SYNC, root, "custody", CASE, digest) == digest
        assert _as(OUTSIDER, root, "outsider") == "outsider denied"
        assert _as(SYNC, root, "wrong-digest", CASE, "0" * 64) == "wrong-digest refused"
        newer = jobs.regenerate_job(root, JOB)["generation_id"]
        assert newer != CASE
        assert _as(OBS, root, "stale-store") == "stale issuance refused"
        assert _as(SYNC, root, "missing", newer, digest) == "missing refused"
        # Misfile the exact old bytes under a *real successor's* name. This
        # administrator-only fixture action also preserves the owner and exact ACL.
        wrong = leaf / f"{JOB}.{newer}.rejection-preflight-v2.json"
        wrong.write_bytes(before[-1])
        os.chown(wrong, OBS, OBS)
        _acl(wrong, f"u::r--,u:{SYNC}:r--,g::---,m::r--,o::---")
        assert sha256(wrong.read_bytes()).hexdigest() == digest
        assert _as(SYNC, root, "wrong-generation", newer, digest) == "wrong-generation refused"
        assert _as(SYNC, root, "sync-read", CASE, digest) == digest  # original historical address only
        assert _identity(artifact) == before
        assert (root / "vault/marker").read_bytes() == b"untouched fixture"
        print(f"observer={OBS} sync={SYNC} outsider={OUTSIDER} caps=0; four targets; Sync mutations denied=6; "
              f"old-issuance/new-generation/digest refused; unchanged inode/bytes; "
              f"crash exits={('81,82' if stop_points else 'none')}; proof={digest}")


@pytest.mark.parametrize("problem", ["file-acl", "directory-acl", "default-acl", "parent-owner",
                                     "hardlink", "symlink", "fifo", "oversized", "conflict"])
def test_ineligible_custody_is_never_repaired(problem):
    _guard()
    with tempfile.TemporaryDirectory(prefix="oa321-invalid-", dir="/tmp") as td:
        root, leaf = _fixture(Path(td))
        digest = _as(OBS, root, "store")
        path = leaf / f"{JOB}.{CASE}.rejection-preflight-v2.json"
        if problem == "file-acl":
            _acl(path, f"u:{OUTSIDER}:r--")  # same numeric 0440, not the same access policy
        elif problem == "directory-acl":
            _acl(leaf, f"u:{OUTSIDER}:r-x")
        elif problem == "default-acl":
            _acl(leaf, f"d:u:{OUTSIDER}:r-x")
        elif problem == "parent-owner":
            os.chown(leaf.parent, OUTSIDER, OUTSIDER)
        elif problem == "hardlink":
            os.link(path, leaf / "alias")
        elif problem == "symlink":
            path.rename(leaf / "original")
            path.symlink_to("original")
        elif problem == "fifo":
            path.rename(leaf / "original")
            os.mkfifo(path, 0o600)
        elif problem == "oversized":
            path.write_bytes(b"x" * (16 * 1024 + 1))
        else:
            # Different canonical bytes under the right job/gen and valid
            # custody. Sync's expected digest and Observer's byte replay both fail.
            data = path.read_bytes().replace(b'"recipe_sha256":"' + b"d" * 64,
                                             b'"recipe_sha256":"' + b"e" * 64)
            assert sha256(data).hexdigest() != digest
            path.write_bytes(data)
        info = path.lstat()
        assert _as(SYNC, root, "refuse-read", digest) == "refused"
        assert _as(OBS, root, "refuse-store") == "refused"
        after = path.lstat()
        assert (after.st_ino, after.st_ctime_ns, after.st_size) == (info.st_ino, info.st_ctime_ns, info.st_size)


if __name__ == "__main__":
    print(_role(int(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:]))
