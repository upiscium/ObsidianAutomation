"""Disposable Git → managed producer → wire DAV → fixed handoffs → loopback Dashboard."""
from __future__ import annotations

from contextlib import nullcontext
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import threading

import pytest

from obsidian_automation import core_audit_status_file as handoff
from obsidian_automation import core_promotion_transport as transport
from obsidian_automation import managed_promotion_deployment as managed
from obsidian_automation.core_ordered_observation import CONFLICT_REASON
from obsidian_automation.core_promotion_transport import load_checkpoint
from test_317_core_audit_status import status_dir
from test_317_ordered_dashboard import _serving
from test_317_ordered_witness import REL, cycle
from test_admin_dashboard import response
from test_core_live_reconciliation import SECRET
from test_promotion_deployment import _commit, _git

HUMAN = b"a different edit made after preflight\n"
TARGET = "/dav/Vault/" + REL


@pytest.fixture
def wire_dav(monkeypatch, cycle):
    """Keep production request/response framing. Only the socket is plain HTTP, to loopback."""
    state = {"body": cycle[1].files[REL], "etag": '"v1"', "requests": [], "inject": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path != TARGET:
                return self.send_error(404)
            body, etag = state["body"], state["etag"]
            state["requests"].append(("GET", 200, etag, body))
            self.send_response(200)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):
            if self.path != TARGET:
                return self.send_error(404)
            put_body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if state["inject"]:
                state["inject"] = False
                state["body"], state["etag"] = HUMAN, '"third-party"'
            # Enforce the precondition against the actual current version, not a scripted 412.
            guard = self.headers.get("If-Match")
            code = 412 if guard != state["etag"] else 204
            if code == 204:
                state["body"], state["etag"] = put_body, '"v2"'
            state["requests"].append(("PUT", code, guard, put_body))
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    def connect(parsed, *, timeout):
        assert (parsed.scheme, parsed.hostname, parsed.port) == ("https", "127.0.0.1", server.server_port)
        return HTTPConnection(*server.server_address, timeout=timeout)
    monkeypatch.setattr(transport, "_connection", connect)
    try:
        yield f"https://127.0.0.1:{server.server_port}/dav/Vault", state
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()
        assert not thread.is_alive()


def _snapshot(path):
    return path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()


@pytest.fixture
def conflicted_dashboard(cycle, status_dir, wire_dav, tmp_path, monkeypatch, capsys):
    args, _, base, head, after, checkpoint = cycle
    url, wire = wire_dav
    directory, fd, uid = status_dir
    monkeypatch.setattr(handoff, "_directory", lambda _: nullcontext(fd))
    monkeypatch.setattr(handoff, "_producer_uid", lambda: uid)
    run = managed.run_promotion_cycle
    monkeypatch.setattr(managed, "run_promotion_cycle", lambda **opts: run(
        **opts, git_runner=args["git_runner"], repository_url=args["repository_url"]))
    command = ["--core-audit-status", "--core-ordered-status", "--base-url", url, "--username", args["username"],
               "--state-root", str(args["state_root"]), "--config", str(args["config_path"]),
               "--password-file", str(args["password_file"])]
    assert managed.main(command) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["ordered_delivery"] == "recorded" and first["result"] == "promoted"
    assert wire["body"] == after and [(m, s) for m, s, _, _ in wire["requests"]] == [
        ("GET", 200), ("PUT", 204), ("GET", 200)]

    assert managed.main(command) == 0
    assert json.loads(capsys.readouterr().out)["audit_delivery"] == "recorded" and len(wire["requests"]) == 4
    prior_success = handoff.read_last_ordered()
    prior_audit = handoff.read_last_audit()
    assert prior_success.verified_at <= prior_audit.observed_at and prior_success.scope_sha256 == prior_audit.scope_sha256
    assert handoff.read_last_conflict() is None

    def prior_evidence():
        return {p.name: _snapshot(p) for p in (
            checkpoint, directory / handoff._LEAF, directory / handoff._ORDERED_LEAF,
            *(args["state_root"] / "receipts").iterdir())}
    before = prior_evidence()
    assert prior_success.receipt_sha256 + ".promotion-receipt.json" in before
    source = tmp_path / "source"
    desired = b"const version = 3;\n"
    (source / REL).write_bytes(desired)
    next_head = _commit(source, "Update task system again")
    _git(Path(args["repository_url"]), "fetch", str(source), "main:main")
    wire["inject"] = True
    assert managed.main(command) == 3
    output = capsys.readouterr()
    assert output.out == "" and output.err.strip() == "conflict: promotion transport conflict; conflict_delivery=recorded"
    failed = wire["requests"][4:]
    assert failed == [("GET", 200, '"v2"', after), ("PUT", 412, '"v2"', desired), ("GET", 200, '"third-party"', HUMAN)]
    assert load_checkpoint(checkpoint).last_observed_core_commit == head
    assert prior_evidence() == before and (directory / handoff._CONFLICT_LEAF).is_file()
    incident = handoff.read_last_conflict()
    assert incident.observed_at >= prior_audit.observed_at and incident.scope_sha256 == prior_success.scope_sha256
    assert incident.reason == CONFLICT_REASON

    service = {"id": "core-promotion", "label": "Core Promotion", "schedule": "scheduled",
               "latest_execution": "failed", "health": "failed"}
    n = len(wire["requests"])
    with _serving(observer=lambda: [service], ai_observer=lambda: {"freshness": "unavailable"},
                  core_observer=handoff.read_last_audit, core_ordered_observer=handoff.read_last_ordered,
                  core_conflict_observer=handoff.read_last_conflict) as app:
        code, _, raw = response(app)
        view = json.loads(raw)["core_promotion"]
        assert code == 200 and view["result"] == "matched_when_read" and view["up_to_date"] is None
        assert view["last_verified_promotion"] == first["ordered_this_run"]
        assert (first["ordered_this_run"]["base_commit"], first["ordered_this_run"]["head_commit"]) == (base, head)
        assert view["last_promotion_conflict"] == {
            "scope": "ordered_core_changes", "result": "conflict", "reason": CONFLICT_REASON,
            "base_commit": head, "head_commit": next_head,
            "observed_at": incident.observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z")}
        assert all(v not in raw for v in (REL.encode(), SECRET.encode(), url.encode(), HUMAN.strip(),
                   b"third-party", incident.plan_sha256.encode(), incident.scope_sha256.encode(),
                   prior_success.receipt_sha256.encode()))
        assert len(wire["requests"]) == n
        measurements = {
            "failed_attempt": [(m, status) for m, status, _, _ in failed],
            "attempt_puts": sum(m == "PUT" for m, _, _, _ in failed),
            "readback_matches_desired": failed[-1][3] == desired, "hand_edit_preserved": wire["body"] == HUMAN,
            "prior_checkpoint_and_receipt_unchanged": prior_evidence() == before,
            "dashboard_extra_dav": len(wire["requests"]) - n,
        }
        yield app, view, measurements
    assert wire["body"] == HUMAN and len(wire["requests"]) == n and prior_evidence() == before


def test_412_readback_conflict_is_published_without_changing_success_or_retry(conflicted_dashboard):
    _, view, measurements = conflicted_dashboard
    print(json.dumps({**measurements,
                      "last_promotion_conflict": view["last_promotion_conflict"],
                      "last_verified_promotion": view["last_verified_promotion"]},
                     ensure_ascii=False))


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for served Dashboard JS")
def test_served_core_card_displays_both_observations(conflicted_dashboard):
    app, view, _ = conflicted_dashboard
    proc = subprocess.run(["node", str(Path(__file__).with_name("core_conflict_card.cjs")), str(app.server_port)],
                          capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    success, conflict = view["last_verified_promotion"], view["last_promotion_conflict"]
    assert "最後に検証できた反映: 送信後に予定状態を確認（現在状態の証明ではありません）" in rows
    assert "検証日時: " + success["verified_at"] in rows
    assert "基準 / 反映リビジョン: " + success["base_commit"][:12] + " / " + success["head_commit"][:12] in rows
    assert any("最後に観測した反映競合" in row and "HTTP 412" in row and "不一致" in row for row in rows)
    assert "競合観測日時: " + conflict["observed_at"] in rows
    assert "競合した基準 / 対象リビジョン: " + conflict["base_commit"][:12] + " / " + conflict["head_commit"][:12] in rows
    print(json.dumps(rows, ensure_ascii=False))
