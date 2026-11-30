"""End-to-end tests for the explicitly exported #309 cleanup observation."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import http.client
import selectors
import stat
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest

SYNC, WEB = 10012, 10015
OTHER = "b" * 64


def _role(uid: int, operation: str, *args: str) -> None:
    assert os.getresuid() == (uid,) * 3 and os.getresgid() == (uid,) * 3
    assert not os.getgroups()
    fields = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    assert int(fields["CapEff"], 16) == int(fields["CapPrm"], 16) == 0
    if operation == "export":
        from obsidian_automation.rejection_cleanup_snapshot import export_cleanup_snapshot
        export_cleanup_snapshot(Path(args[0]), Path(args[1]), sync_uid=SYNC, dashboard_gid=WEB)
        return
    if operation == "settled-control":
        # Independent journal-level control, same job/source data, different
        # generation. Not a claim of another HTTP operation. No live checks.
        from test_309_cleanup_observation import add_settled_control
        add_settled_control(Path(args[0]), OTHER)
        return
    if operation == "serve":
        from test_admin_dashboard import fixture_observer
        from obsidian_automation.admin_ai_status import load_ai_health
        from obsidian_automation.admin_dashboard import make_server
        status_file, ai_file = map(Path, args)
        with make_server(port=0, cleanup_status_file=status_file, cleanup_sync_uid=SYNC,
                         observer=fixture_observer, ai_observer=lambda: load_ai_health(path=ai_file)) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                print(server.server_address[1], flush=True)
                assert sys.stdin.buffer.read(1) == b""  # supervisor EOF, not an HTTP control route
            finally:
                server.shutdown()
                thread.join(timeout=5)
            assert all("obsidian_automation." + name not in sys.modules for name in (
                "rejection_fixture_cleanup", "rejection_delete_journal", "rejection_cleanup_snapshot"))
        return
    if operation == "read":
        from obsidian_automation.admin_cleanup_status import load_cleanup_status
        print(json.dumps(load_cleanup_status(path=Path(args[0]), sync_uid=SYNC)))
        return
    if operation == "probe":
        raw_root, status_file, raw_file = map(Path, args)
        for path in (raw_root, raw_file):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
            except PermissionError:
                continue
            else:
                os.close(fd)
                raise AssertionError(f"WEB unexpectedly opened private path {path}")
        try:
            fd = os.open(status_file, os.O_WRONLY | os.O_CLOEXEC)
        except PermissionError:
            pass
        else:
            os.close(fd)
            raise AssertionError("WEB unexpectedly opened snapshot for writing")
        print("raw_read_denied snapshot_write_denied", flush=True)
        return
    raise AssertionError(operation)


def _child(uid: int, operation: str, *args: object) -> subprocess.Popen:
    env = {"PATH": "/opt/qa/bin:/usr/bin:/bin", "HOME": "/nonexistent",
           "PYTHONPATH": "/work/src-tree/src:/work/src-tree/tests",
           "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()),
                             str(uid), operation, *(str(a) for a in args)],
                            user=uid, group=uid, extra_groups=[], cwd="/work/src-tree",
                            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, bufsize=1)


def _entries(root: Path) -> dict:
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            st = path.stat()
            result[str(path.relative_to(root))] = (
                st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_uid, st.st_gid,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return result


@contextmanager
def observed_home(label: str):
    """Yield (HTTP port, fixture Run, fixed snapshot file) for an offline client."""
    if label not in {"normal", "conflict", "uncertain", "mixed", "no_reply", "reconciled"}:
        raise ValueError(label)
    from test_309_fixture_cleanup_wire import PATHS, scenario
    from test_321_handoff_uids import _acl, _guard
    from obsidian_automation.pre_review_status import build_status
    _guard()
    with scenario(prepare=label != "normal", fence=label != "normal") as run:
        if label == "conflict":
            assert run()["stage"] == "input"
            assert run()["stage"] == "context"
            run.dav.before_delete = lambda dav, path: dav.edit(path, b"manual edit retained in Generation")
            assert run()["status"] == "if_match_failed"
            assert run.deletes()[-1] == (PATHS[2], '"r1"', 412)
            assert run.dav.files[PATHS[2]] == b"manual edit retained in Generation"
        elif label in ("uncertain", "mixed", "reconciled"):
            assert run()["stage"] == "input"
            run.dav.fault_next("DELETE", PATHS[1], "lost_after")
            assert run()["status"] == "response_unknown"
            if label == "mixed":
                _once(SYNC, "settled-control", run.root)
            elif label == "reconciled":
                sends = run.deletes()
                assert run()["status"] == "absent_after_uncertain"  # explicit Sync step, BEFORE any projection/view
                assert run.deletes() == sends
        elif label == "no_reply":
            run("crash_after_send", rc=79)  # durable start but no recorded response

        # Derived from the actual fixture's rejected generation, not hard-coded "OK".
        ai_status = build_status(run.root).to_json_bytes()
        before_wire = list(run.dav.calls)
        before_files = dict(run.dav.files)
        before_private = _entries(run.root)
        before_attempts = sum(k.endswith("-start-v1.json") for k in before_private)

        with tempfile.TemporaryDirectory(prefix="oa309-status-", dir="/work") as base_name:
            base = Path(base_name)
            # The existing independent Pre-review reader opens its parent
            # O_RDONLY, not O_PATH. This directory contains only handoffs,
            # never the private source, and Sync needs only traverse here.
            _acl(base, f"u:{SYNC}:--x,u:{WEB}:r-x,g::---,m::r-x,o::---")
            base_stat = base.stat()
            assert base_stat.st_uid == base_stat.st_gid == 0
            status_dir = base / "status"
            status_dir.mkdir()
            os.chown(status_dir, SYNC, WEB)
            # CAP_FSETID is intentionally absent. Provision as a member of
            # the directory's group in this disposable child only.
            subprocess.run(["/bin/chmod", "2710", str(status_dir)], group=WEB, extra_groups=[], check=True, timeout=5)
            ai_file = base / "ai-health.json"
            ai_file.write_bytes(ai_status)
            os.chown(ai_file, 0, WEB)
            ai_file.chmod(0o440)
            _once(SYNC, "export", run.root, status_dir)
            status_file = status_dir / "cleanup-status.json"
            st = status_file.stat()
            assert stat.S_IMODE(st.st_mode) == 0o440 and st.st_uid == SYNC and st.st_gid == WEB
            assert stat.S_IMODE(status_dir.stat().st_mode) == 0o2710
            assert status_dir.stat().st_uid == SYNC and status_dir.stat().st_gid == WEB
            snapshot = status_file.read_bytes()
            print("SANITIZED_SNAPSHOT " + label + " " + base64.b64encode(snapshot).decode("ascii"))
            raw = run.root/"17-Human-Projection-Result"
            source = next(raw.glob("*.projection-result.json" if label == "normal" else "*.delete-intent-v1.json"))
            assert _once(WEB, "probe", raw, status_file, source) == "raw_read_denied snapshot_write_denied"
            before_handoff = _entries(base)
            web = _child(WEB, "serve", status_file, ai_file)
            try:
                assert web.stdout is not None
                with selectors.DefaultSelector() as selector:
                    selector.register(web.stdout, selectors.EVENT_READ)
                    assert selector.select(8), "Dashboard process did not start"
                line = web.stdout.readline()
                assert line.strip().isdigit(), web.stderr.read()[-1200:]
                port = int(line)
                assert web.poll() is None
                yield port, run, status_file
            finally:
                web.stdin.close()
                assert web.wait(timeout=5) == 0, web.stderr.read()[-1200:]
                web.stderr.close()
                web.stdout.close()

            assert run.dav.calls == before_wire
            assert run.dav.files == before_files
            after_private = _entries(run.root)
            assert after_private == before_private
            assert sum(k.endswith("-start-v1.json") for k in after_private) == before_attempts
            assert _entries(base) == before_handoff
            print("DASH_TRACE " + json.dumps({
                "label": label, "calls_before": len(before_wire), "calls_after": len(run.dav.calls),
                "files_before": len(before_files), "files_after": len(run.dav.files),
                "attempts_before": before_attempts,
                "attempts_after": sum(k.endswith("-start-v1.json") for k in after_private),
                "methods_before": Counter(row[0] for row in before_wire),
                "methods_after": Counter(row[0] for row in run.dav.calls),
                "private_files_compared": len(before_private),
                "snapshot_mode": oct(stat.S_IMODE(st.st_mode)),
                "snapshot_uid": st.st_uid, "snapshot_gid": st.st_gid,
                "web_write_denied": True, "raw_read_denied": True,
            }, separators=(",", ":")))


def _once(uid, operation, *args):
    with _child(uid, operation, *args) as proc:
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, err[-1600:]
        return out.strip()


def _request(port: int, method: str, path: str) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


@pytest.mark.parametrize("label", ["normal", "conflict", "uncertain", "mixed", "no_reply", "reconciled"])
def test_dashboard_reads_only_explicit_sanitized_snapshot(label):
    from test_validation_rejection_cleanup_attestation import CASE
    with observed_home(label) as (port, run, status_file):
        before_wire = len(run.dav.calls)
        for _ in range(2):
            code, body = _request(port, "GET", "/")
            assert code == 200 and b'id="cleanup-cases"' in body
            code, js = _request(port, "GET", "/static/app.js")
            assert code == 200 and b"/api/v1/cleanup-status" in js
            code, regular = _request(port, "GET", "/api/v1/status")
            pipeline = json.loads(regular)["ai_pipeline"]
            assert code == 200 and pipeline["deterministic_rejections"] == 1
            assert pipeline["incidents"] == [] and pipeline["health"] == "ok"
            assert pipeline["review_count"] == pipeline["operational_failures"] == 0
            code, payload = _request(port, "GET", "/api/v1/cleanup-status")
            assert code == 200
            parsed = json.loads(payload)
            assert parsed["coverage"] == "complete" and parsed["freshness"] == "fresh"
            if label == "normal":
                assert parsed["cases"] == []
            else:
                assert len(parsed["cases"]) == (2 if label == "mixed" else 1)
                assert parsed["cases"][0]["generation_id"] == CASE
                targets = parsed["cases"][0]["targets"]
                assert [row["stage"] for row in targets] == [
                    "input", "context", "generation", "validation"]
                if label == "conflict":
                    assert [row["state"] for row in targets] == [
                        "absent_after_ack", "absent_after_ack", "conflict_412", "not_attempted"]
                    assert targets[2]["http_status"] == 412 and targets[2]["hold"] is None
                elif label in ("uncertain","mixed","reconciled"):
                    assert [row["state"] for row in targets] == [
                        "absent_after_ack", "absent_after_uncertain" if label == "reconciled" else "response_unknown",
                        "not_attempted", "not_attempted"]
                    assert targets[1]["http_status"] is None
                else:
                    assert [row["state"] for row in targets] == ["reply_missing", *(["not_attempted"]*3)]
                    assert targets[0]["http_status"] is None and targets[0]["attempt"] == 1
                if label == "mixed":
                    other = parsed["cases"][1]
                    assert other["generation_id"] == OTHER
                    assert [t["state"] for t in other["targets"]] == ["absent_after_ack"] * 4
            code, head = _request(port, "HEAD", "/api/v1/cleanup-status")
            assert code == 200 and head == b""
        assert len(run.dav.calls) == before_wire
        # Raw result journal remains inaccessible to the web identity, while
        # the fixed status file is readable but never writable.
        print("DASH_TRACE " + json.dumps({
            "label": label, "http": ["GET /", "GET /static/app.js",
                                     "GET /api/v1/status", "GET/HEAD /api/v1/cleanup-status"] * 2,
            "calls_before": before_wire, "calls_after": len(run.dav.calls),
            "displayed_freshness": parsed["freshness"],
            "displayed_cases": len(parsed["cases"]),
            "web_uid": WEB, "web_write_denied": True,
        }, separators=(",", ":")))


def test_reader_never_trusts_replacement_link_mode_owner_or_acl():
    from test_321_handoff_uids import _acl, _guard
    from datetime import datetime, timezone
    from obsidian_automation.artifact_lifecycle import _canonical_json_bytes
    _guard()
    with tempfile.TemporaryDirectory(dir="/work") as d:
        base = Path(d)
        base.chmod(0o711)
        out = base/"out"
        out.mkdir()
        os.chown(out, SYNC, WEB)
        subprocess.run(["/bin/chmod","2710",str(out)],group=WEB,extra_groups=[],check=True,timeout=5)
        path = out/"cleanup-status.json"
        raw = _canonical_json_bytes({"record_version":1,"kind":"cleanup_journal_observation","coverage":"complete",
                                     "cases":[],"observed_at":datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})

        def create():
            path.write_bytes(raw)
            os.chown(path,SYNC,WEB)
            path.chmod(0o440)

        def assert_unknown(p=path):
            result = json.loads(_once(WEB,"read",p))
            assert result == {"freshness":"unavailable","coverage":"unknown","cases":[],"observed_at":None}

        assert_unknown()
        create()
        assert json.loads(_once(WEB,"read",path))["freshness"] == "fresh"
        assert json.loads(_once(SYNC,"read",path))["freshness"] == "unavailable"
        (base/"linked-dir").symlink_to(out, target_is_directory=True)
        assert_unknown(base/"linked-dir"/path.name)
        for issue in ("alias","symlink","wrong-owner","group-write","acl","fifo"):
            if issue == "alias":
                os.link(path,base/"hardlink")
            elif issue == "symlink":
                path.symlink_to(base/"previous-alias")
            elif issue == "wrong-owner":
                create()
                os.chown(path,0,WEB)
            elif issue == "group-write":
                create()
                path.chmod(0o460)
            elif issue == "acl":
                create()
                _acl(path,"u:10013:r--")
            else:
                os.mkfifo(path,0o440)
                os.chown(path,SYNC,WEB)
            assert_unknown()
            path.rename(base/("previous-"+issue))  # preserve fixture evidence; never modify an aliased inode


if __name__ == "__main__":
    _role(int(sys.argv[1]), sys.argv[2], *sys.argv[3:])
