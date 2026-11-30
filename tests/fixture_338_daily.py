"""Isolated real-filesystem and HTTP fixture for daily replay acceptance."""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from obsidian_automation import github_daily_production as production
from obsidian_automation.github_daily_progress import DailyProgressProjection, parse_grounded_summary
from test_github_daily_progress import _collected_bundle, _daily, _summary_bytes
from test_github_daily_production import _root


@dataclass
class DailyLab:
    root: Path
    pipeline: Path
    password_file: Path
    projection: DailyProgressProjection
    result_path: Path
    ref_path: Path
    projection_path: Path
    original: bytes
    desired: bytes
    server: HTTPServer
    calls: list[tuple[str, int]]
    writes: list[bytes]
    state: dict

    @property
    def body(self) -> bytes | None:
        return self.state["body"]

    @body.setter
    def body(self, value: bytes | None) -> None:
        self.state["body"] = value


@pytest.fixture
def daily_lab(tmp_path):
    target = "2026-10-05"
    root = _root(tmp_path)
    pipeline = tmp_path / "pipeline"
    pipeline.mkdir()
    (pipeline / "24-Locks").mkdir()
    password_file = tmp_path / "test-only-password"
    password_file.write_text("fixture-only-marker\n", encoding="utf-8")
    password_file.chmod(0o600)

    production.enqueue_date(root, target)
    collected, issue, commit = _collected_bundle()
    evidence_path = production.persist_daily_evidence(root / production.EVIDENCE_DIR, collected)
    bundle = production.load_evidence_bundle(evidence_path)
    production._write_ref(
        production._ref_path(root / production.EVIDENCE_DIR, target),
        {"record_version": 1, "stage": "evidence", "date": target,
         "evidence_sha256": bundle.sha256},
    )
    summary_data = _summary_bytes(bundle, issue, commit)
    summary = parse_grounded_summary(summary_data, bundle=bundle)
    summary_path = (
        root / production.SUMMARY_DIR / "github-daily-summary" / "final"
        / f"{summary.sha256}.github-daily-grounded-summary.json"
    )
    summary_path.parent.mkdir(parents=True)
    summary_path.write_bytes(summary_data)
    production._write_ref(
        production._ref_path(root / production.SUMMARY_DIR, target),
        {"record_version": 1, "stage": "summary", "date": target,
         "evidence_sha256": bundle.sha256,
         "grounded_summary_sha256": summary.sha256},
    )
    assert production.render_pending(root) == (target,)
    projection_digest, projection_path, projection = production._projection_for_date(root, target)
    result_path = (
        root / production.TRANSPORT_DIR /
        f"{projection_digest}.github-daily-progress.transport-result.json"
    )
    ref_path = production._ref_path(root / production.TRANSPORT_DIR, target)

    original = _daily("# Project Progress\nOld progress.\n")
    desired = _daily("# Project Progress\n" + projection.section_body)
    calls: list[tuple[str, int]] = []
    writes: list[bytes] = []
    state = {"body": original, "put_reply": 204, "framing": "length"}
    expected_path = "/vault/" + projection.target_path

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            return

        def do_GET(self):
            if self.path != expected_path:
                calls.append(("GET", 400))
                self.send_error(400)
                return
            body = state["body"]
            status = 404 if body is None else 200
            calls.append(("GET", status))
            self.send_response(status)
            if body is not None:
                etag = '"' + hashlib.sha256(body).hexdigest() + '"'
                self.send_header("ETag", etag)
                if state["framing"] in ("length", "short"):
                    self.send_header("Content-Length", str(len(body) + int(state["framing"] == "short")))
                elif state["framing"] in ("chunked", "unfinished_chunk"):
                    self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if body is not None:
                if state["framing"] in ("chunked", "unfinished_chunk"):
                    self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
                    if state["framing"] == "chunked":
                        self.wfile.write(b"0\r\n\r\n")
                else:
                    self.wfile.write(body)

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "-1"))
            received = self.rfile.read(length) if length >= 0 else b""
            etag = '"' + hashlib.sha256(state["body"]).hexdigest() + '"' if state["body"] is not None else None
            valid = (
                self.path == expected_path
                and length == len(received)
                and received == desired
                and etag is not None
                and self.headers.get("If-Match") == etag
            )
            status = int(state["put_reply"]) if valid else 412
            calls.append(("PUT", status))
            if valid:
                state["body"] = received
                writes.append(received)
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    lab = DailyLab(root, pipeline, password_file, projection, result_path,
                   ref_path, projection_path, original, desired, server,
                   calls, writes, state)
    try:
        yield lab
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        assert not thread.is_alive()
