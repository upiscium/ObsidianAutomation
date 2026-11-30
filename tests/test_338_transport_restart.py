"""#338: restart the actual downstream CLI against one disposable DAV note.

The upstream Evidence/Summary are synthetic, not collected/generated here.
The only transport substitution routes a fixed fixture HTTPS origin to a
loopback server. No changes to trusted credentials, deployment or timers.
"""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import http.client
import io
import json
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from obsidian_automation import core_promotion_transport as wire
from obsidian_automation import github_daily_production as prod, github_daily_progress as progress
from fixture_338_daily import daily_lab


DAY = "2026-10-05"
CUT = 75  # Only the disposable child exits; Python cleanup is deliberately not run.
SPAWN = multiprocessing.get_context("spawn")


def child(root, pipeline, marker, projection_path, result_path, port, mode, cut, barrier, pipe):
    def loopback(parsed, *, timeout):
        assert parsed.scheme == "https" and parsed.netloc == "daily.invalid"
        assert parsed.path == "/vault/" + progress.daily_target_path(DAY)
        return http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)

    real_request, real_write, real_rename = progress._real_http_request, prod._write_ref, prod._rename_noreplace
    real_pending = prod._pending_dates

    def request(**kw):
        if cut == "intent_before_send" and kw["method"] == "PUT":
            os._exit(CUT)
        response = real_request(**kw)
        if cut == "effect_before_receipt" and kw["method"] == "PUT":
            os._exit(CUT)
        return response

    def write_ref(path, payload):
        if cut == "receipt_before_ref" and payload["stage"] == "transport":
            assert result_path.is_file() and not path.exists()
            os._exit(CUT)
        return real_write(path, payload)

    def rename(fd, temporary, final):
        real_rename(fd, temporary, final)
        if cut == "ref_before_dirsync" and final == f"{DAY}.ref.json":
            assert Path(os.readlink(f"/proc/self/fd/{fd}")) == result_path.parent
            os._exit(CUT)

    def pending(*args):
        dates = real_pending(*args)
        if barrier is not None:
            assert dates == (DAY,)
            barrier.wait(timeout=8)  # both scans saw pending before either takes the I/O lock
        return dates

    out, err = io.StringIO(), io.StringIO()
    with (patch.object(wire, "_connection", loopback), patch.object(progress, "_real_http_request", request),
          patch.object(prod, "_write_ref", write_ref), patch.object(prod, "_rename_noreplace", rename),
          patch.object(prod, "_pending_dates", pending), redirect_stdout(out), redirect_stderr(err)):
        common = ["--base-url", "https://daily.invalid/vault", "--username", "fixture",
                  "--password-file", str(marker), "--timeout", "4"]
        if mode == "production":
            rc = prod.apply_main([*common, "--root", str(root), "--pipeline-root", str(pipeline)])
        else:
            rc = progress.apply_main([*common, "--projection", str(projection_path),
                                      "--result", str(result_path), "--state-root", str(pipeline)])
    pipe.send((rc, out.getvalue().strip(), err.getvalue().strip()))
    pipe.close()


@contextmanager
def writer(lab, *, mode="production", cut=None, barrier=None):
    recv, send = SPAWN.Pipe(duplex=False)
    proc = SPAWN.Process(target=child, args=(lab.root, lab.pipeline, lab.password_file, lab.projection_path,
                                            lab.result_path, lab.server.server_port, mode, cut, barrier, send))
    proc.start()
    send.close()
    try:
        yield proc, recv
    finally:
        if proc.is_alive():
            proc.terminate()
        proc.join(5)
        recv.close()
        proc.close()


def finish(pair, cut=None):
    proc, recv = pair
    proc.join(12)
    assert proc.exitcode == (CUT if cut else 0)
    return None if cut else recv.recv()


def run(lab, *, mode="production", cut=None):
    with writer(lab, mode=mode, cut=cut) as pair:
        return finish(pair, cut)


def frozen(path):
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, path.read_bytes()


def completed(lab, outcome):
    raw = lab.result_path.read_bytes()
    receipt = progress.parse_transport_result(raw)
    assert (receipt.date, receipt.target_path, receipt.projection_sha256) == (
        DAY, lab.projection.target_path, lab.projection.sha256)
    assert receipt.after_content_sha256 == hashlib.sha256(lab.desired).hexdigest()
    assert receipt.outcome == outcome
    ref = json.loads(lab.ref_path.read_bytes())
    assert ref["outcome"] == outcome and ref["transport_result_sha256"] == hashlib.sha256(raw).hexdigest()
    observed = prod.live_status(lab.root, DAY)
    assert observed["complete"] is True and observed["stages"]["transport_outcome"] == outcome


@pytest.mark.parametrize("cut,reply,expected", [
    ("effect_before_receipt", 204, "already_desired"),
    ("receipt_before_ref", 204, "applied"), ("receipt_before_ref", 503, "recovered"),
    ("ref_before_dirsync", 204, "applied"),
])
def test_process_cutpoints(daily_lab, cut, reply, expected, monkeypatch):
    lab = daily_lab
    lab.state["put_reply"] = reply
    run(lab, cut=cut)
    assert lab.writes == [lab.desired] and lab.body == lab.desired
    initial = [("GET", 200), ("PUT", reply)]
    if cut != "effect_before_receipt":
        initial += [("GET", 200)]
    assert lab.calls == initial
    assert lab.result_path.exists() == (cut != "effect_before_receipt")
    prior = frozen(lab.result_path) if lab.result_path.exists() else None
    prior_ref = frozen(lab.ref_path) if lab.ref_path.exists() else None
    if cut == "ref_before_dirsync":
        assert prior_ref is not None
        sync = os.fsync
        seen = []

        def cannot_reaffirm(fd):
            if os.readlink(f"/proc/self/fd/{fd}") == str(lab.ref_path.parent):
                seen.append("ref parent")
                raise OSError("fixture durability unconfirmed")
            sync(fd)

        with monkeypatch.context() as mp:
            mp.setattr(os, "fsync", cannot_reaffirm)
            assert prod.smoke_main(["--profile", "live", "--root", str(lab.root), "--date", DAY]) == 2
            with pytest.raises(prod.DailyProductionError, match="not durable"):
                prod.apply_pending(root=lab.root, pipeline_root=lab.pipeline, base_url="https://daily.invalid/vault",
                                   username="fixture", password_file=lab.password_file)
        assert seen == ["ref parent"] * 2
    else:
        assert prior_ref is None
        assert prod.live_status(lab.root, DAY)["complete"] is False
    rc, out, err = run(lab)
    assert rc == 0 and not err
    assert json.loads(out)["completed"] == ([] if prior_ref else [DAY])
    assert lab.calls[len(initial):] == ([] if prior_ref else [("GET", 200)])
    completed(lab, expected)
    if prior:
        assert frozen(lab.result_path) == prior
    if prior_ref:
        assert frozen(lab.ref_path) == prior_ref
    assert len(lab.writes) == 1
    # Once both local records are attested, skip without consulting or
    # repairing a now-missing external resource. This is historical completion.
    lab.body = None
    before = list(lab.calls)
    assert json.loads(run(lab)[1])["completed"] == []
    assert lab.calls == before and lab.body is None
    print(json.dumps({"cut": cut, "initial": initial, "restart": before[len(initial):],
                      "saved": expected, "terminal_replay_calls": len(lab.calls)-len(before)}))


@pytest.mark.parametrize("mode", ["production", "standalone"])
@pytest.mark.parametrize("change", ["reverted", "external_section", "missing"])
def test_receipt_is_not_authority_to_repair_a_changed_note(daily_lab, mode, change):
    lab = daily_lab
    run(lab, cut="receipt_before_ref")
    original = frozen(lab.result_path)
    lab.body = {"reverted": lab.original, "external_section": lab.desired+b"\nHand edit.\n", "missing": None}[change]
    before = lab.body
    rc, out, err = run(lab, mode=mode)
    if change == "missing" and mode == "production":
        assert rc == 0 and json.loads(out)["retryable"] == [DAY] and json.loads(out)["completed"] == []
    else:
        assert rc == (2 if mode == "production" else 4 if change == "missing" else 3) and err
    assert lab.calls[3:] == [("GET", 404 if change == "missing" else 200)] and lab.body == before
    assert frozen(lab.result_path) == original and not lab.ref_path.exists()
    assert prod.live_status(lab.root, DAY)["complete"] is False


def test_concurrent_pending_scans_do_not_redispatch(daily_lab):
    lab = daily_lab
    barrier = SPAWN.Barrier(2)
    with writer(lab, barrier=barrier) as a, writer(lab, barrier=barrier) as b:
        outputs = [finish(a), finish(b)]
    assert all(rc == 0 and not err for rc, _, err in outputs)
    assert lab.writes == [lab.desired]
    completed(lab, "applied")
    print(json.dumps({"concurrent": [json.loads(out)["completed"] for _,out,_ in outputs], "calls": lab.calls}))
    assert lab.calls == [("GET", 200), ("PUT", 204), ("GET", 200)]
    assert sorted(json.loads(out)["completed"] for _, out, _ in outputs) == [[], [DAY]]


@pytest.mark.parametrize("contradiction", ["outcome", "sha", "receipt_missing", "other_projection", "ambiguous_ref"])
def test_contradictory_terminal_ref_is_neither_skipped_nor_repaired(daily_lab, contradiction):
    lab = daily_lab
    assert run(lab)[0] == 0
    rec = json.loads(lab.ref_path.read_bytes())
    if contradiction == "receipt_missing":
        lab.result_path.rename(lab.result_path.with_suffix(".held"))
    else:
        if contradiction == "outcome":
            rec["outcome"] = "already_desired"  # valid enum, but not the first receipt's outcome
        elif contradiction == "ambiguous_ref":
            rec["alternate_outcome"] = "recovered"
        else:
            rec["transport_result_sha256" if contradiction == "sha" else "projection_sha256"] = "f"*64
        lab.ref_path.write_bytes(prod._canonical_json_bytes(rec))
    before = {p.name: frozen(p) for p in lab.ref_path.parent.iterdir()}
    with pytest.raises(prod.DailyProductionError):
        prod.live_status(lab.root, DAY)
    rc, out, err = run(lab)
    assert rc == 2 and not out and err, (rc, out)
    assert lab.calls == [("GET",200),("PUT",204),("GET",200)]
    assert {p.name: frozen(p) for p in lab.ref_path.parent.iterdir()} == before


@pytest.mark.parametrize("mode", ["production", "standalone"])
def test_effect_without_receipt_then_manual_revert_does_not_send_again(daily_lab, mode):
    lab = daily_lab
    run(lab, mode=mode, cut="effect_before_receipt")
    assert lab.writes == [lab.desired] and not lab.result_path.exists() and not lab.ref_path.exists()
    lab.body = lab.original
    code, out, err = run(lab, mode=mode)
    assert code == (2 if mode == "production" else 3) and err, (code, out, lab.calls)
    assert lab.calls == [("GET",200),("PUT",204),("GET",200)]
    assert lab.body == lab.original and not lab.result_path.exists() and not lab.ref_path.exists()


def test_reserved_but_unsent_is_not_authority_to_send(daily_lab):
    lab = daily_lab
    run(lab, cut="intent_before_send")
    intent = lab.result_path.with_name(lab.result_path.name + ".intent.json")
    saved = frozen(intent)
    assert lab.calls == [("GET", 200)] and not lab.writes
    assert run(lab)[0] == 2
    assert lab.calls == [("GET", 200)] * 2 and frozen(intent) == saved
    assert not lab.result_path.exists() and not lab.ref_path.exists()


@pytest.mark.parametrize("kind", ["scope", "projection", "after_hash", "partial"])
def test_inconsistent_or_unbound_intent_never_contacts_dav(daily_lab, kind):
    lab = daily_lab
    run(lab, cut="receipt_before_ref")
    path = lab.result_path.with_name(lab.result_path.name + ".intent.json")
    record = json.loads(path.read_bytes())
    assert set(record) == {"record_version", "stage", "attempt_id", "projection_sha256", "target_scope_sha256",
                           "before_content_sha256", "after_content_sha256"}
    assert record["projection_sha256"] == lab.projection.sha256
    assert record["before_content_sha256"] == hashlib.sha256(lab.original).hexdigest()
    assert record["after_content_sha256"] == hashlib.sha256(lab.desired).hexdigest()
    assert b"daily.invalid" not in path.read_bytes() and b"fixture" not in path.read_bytes()
    if kind == "partial":
        path.write_bytes(b'{"stage":')
    else:
        field = {"scope": "target_scope_sha256", "projection": "projection_sha256", "after_hash": "after_content_sha256"}[kind]
        path.write_bytes(prod._canonical_json_bytes({**record, field: "e"*64}))
    prior, intent, calls = frozen(lab.result_path), frozen(path), list(lab.calls)
    assert run(lab)[0] == 2 and lab.calls == calls
    assert not lab.ref_path.exists() and frozen(lab.result_path) == prior and frozen(path) == intent


@pytest.mark.parametrize("framing", ["short", "unfinished_chunk", "unframed"])
def test_incomplete_or_unqualified_get_cannot_reaffirm_a_saved_result(daily_lab, framing):
    lab = daily_lab
    run(lab, cut="receipt_before_ref")
    saved = frozen(lab.result_path)
    # A prefix equal to all previously desired bytes is not a complete response.
    lab.state["framing"] = framing
    rc, out, _ = run(lab)
    assert rc == 0 and json.loads(out)["retryable"] == [DAY] and json.loads(out)["completed"] == []
    assert frozen(lab.result_path) == saved and not lab.ref_path.exists()
    assert lab.calls[3:] == [("GET",200)] and len(lab.writes) == 1


def test_legacy_v1_receipt_reuse_both_entrypoints_no_new_intent(daily_lab):
    lab = daily_lab
    run(lab, cut="receipt_before_ref")
    # Model a trusted pre-upgrade result (no sidecar in v1); do not reissue
    # a PUT, synthesize an attempt or replace its timestamp with a GET time.
    intent = lab.result_path.with_name(lab.result_path.name + ".intent.json")
    intent.rename(intent.with_suffix(".held"))
    saved = frozen(lab.result_path)
    lab.state["framing"] = "chunked"
    rc, out, _ = run(lab, mode="standalone")
    assert rc == 0 and json.loads(out)["outcome"] == "applied"
    assert json.loads(out)["transport_result_sha256"] == hashlib.sha256(saved[2]).hexdigest()
    assert not lab.ref_path.exists()
    assert run(lab)[0] == 0
    completed(lab, "applied")
    assert lab.calls[3:] == [("GET", 200)]*2 and not intent.exists()
    assert frozen(lab.result_path) == saved


@pytest.mark.parametrize("outcome", ["applied", "recovered", "already_desired"])
def test_matching_ref_hash_cannot_legitimize_an_impossible_outcome(daily_lab, outcome):
    lab = daily_lab
    assert run(lab)[0] == 0
    receipt = progress.parse_transport_result(lab.result_path.read_bytes())
    before = receipt.before_content_sha256 if outcome == "already_desired" else receipt.after_content_sha256
    impossible = replace(receipt, outcome=outcome, before_content_sha256=before).to_json_bytes()
    lab.result_path.write_bytes(impossible)
    ref = json.loads(lab.ref_path.read_bytes())
    lab.ref_path.write_bytes(prod._canonical_json_bytes({
        **ref, "outcome": outcome, "transport_result_sha256": hashlib.sha256(impossible).hexdigest(),
    }))
    assert prod.smoke_main(["--profile","live","--root",str(lab.root),"--date",DAY]) == 2
    assert run(lab)[0] == 2 and len(lab.calls) == 3 and lab.result_path.read_bytes() == impossible


def test_uncertain_intent_directory_must_be_durable_before_put_or_reconciliation(daily_lab, monkeypatch):
    lab = daily_lab
    intent = lab.result_path.with_name(lab.result_path.name + ".intent.json")
    real_fsync = os.fsync
    def refuse_intent(fd):
        if intent.exists() and os.readlink(f"/proc/self/fd/{fd}") == str(intent.parent):
            raise OSError("intent directory fsync unavailable")
        real_fsync(fd)

    def local(parsed, *, timeout):
        assert parsed.netloc == "daily.invalid" and parsed.path == "/vault/"+lab.projection.target_path
        return http.client.HTTPConnection("127.0.0.1", lab.server.server_port, timeout=timeout)

    with monkeypatch.context() as mp:
        mp.setattr(os, "fsync", refuse_intent)
        mp.setattr(wire, "_connection", local)
        for reason in ("not durably published", "cannot be safely admitted"):
            with pytest.raises(progress.DailyProgressError, match=reason):
                prod.apply_pending(root=lab.root, pipeline_root=lab.pipeline, base_url="https://daily.invalid/vault",
                                   username="fixture", password_file=lab.password_file)
        assert intent.is_file() and not lab.result_path.exists() and not lab.ref_path.exists()
        assert lab.calls == [("GET", 200)] and not lab.writes
    # Even after fsync is available, an unsent intent is indistinguishable
    # from an uncertain send. Do not repair a note still at its old bytes.
    assert run(lab)[0] == 2 and lab.calls == [("GET", 200)]*2 and not lab.writes


@pytest.mark.parametrize("url,account", [("https://other.invalid/vault","fixture"),
                                         ("https://daily.invalid/vault","another-fixture")])
def test_pending_dispatch_is_not_reused_for_a_different_target_or_account(daily_lab, monkeypatch, url, account):
    lab = daily_lab
    run(lab, cut="effect_before_receipt")
    monkeypatch.setattr(wire, "_connection", lambda *_a, **_kw: pytest.fail("no DAV on scope mismatch"))
    with pytest.raises(progress.DailyProgressConflict, match="intent binding mismatch"):
        prod.apply_pending(root=lab.root, pipeline_root=lab.pipeline, base_url=url,
                           username=account, password_file=lab.password_file)
    assert not lab.result_path.exists() and not lab.ref_path.exists()


def test_terminal_writer_checks_only_its_permitted_stages(daily_lab, monkeypatch):
    lab = daily_lab
    assert run(lab)[0] == 0
    stage_dir = prod._stage_dir
    read_stages = set()
    def permitted(root, name):
        assert name in {prod.SCHEDULE_DIR, prod.PROJECTION_DIR, prod.TRANSPORT_DIR}
        read_stages.add(name)
        return stage_dir(root, name)

    monkeypatch.setattr(prod, "_stage_dir", permitted)
    monkeypatch.setattr(wire, "_connection", lambda *_a, **_kw: pytest.fail("no DAV on terminal skip"))
    assert prod.apply_pending(root=lab.root, pipeline_root=lab.pipeline, base_url="https://daily.invalid/vault",
                              username="fixture", password_file=lab.password_file) == ((), ())
    assert read_stages == {prod.SCHEDULE_DIR, prod.PROJECTION_DIR, prod.TRANSPORT_DIR}
