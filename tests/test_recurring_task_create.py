"""#596 wire effects: enrolled fixture, private Unix HTTP DAV, real SQLite intents."""
from dataclasses import replace
from datetime import date
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

import pytest

from obsidian_automation import recurring_task_create as writer
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.recurring_create_dav import QualifiedRecurringCreateScope
from obsidian_automation.recurring_task_plans import RecurringTarget
from obsidian_automation.snapshot_setup import SetupStore
from test_303_v1b2_dav_verifier import ORIGIN, PREFIX, VERIFIED
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import setup, VAULT
from test_recurring_inventory import DAY, DEST, REG, SUB, TASK, definition, fixture, run as preview, year_month

TARGET = RecurringTarget("rct_a", DAY)
DESTINATION = f"{VAULT}/{DEST}"
SOURCE = SUB + "/原本.md"


def qualifier(s):
    q = s.qualification
    return QualifiedRecurringCreateScope(q.source_sha256, q.container_id, q.root_chain)


def ensure(fixture, target=TARGET, *, busy=False, **options):
    store, s = fixture
    params = dict(today=DAY, enabled=True, proof=VERIFIED, qualified_scope=qualifier(s),
                  read_factory=s.inventory_factory, create_factory=s.recurring_factory, jst_today=lambda: DAY)
    return writer.ensure_recurring_task(store, FakeFence(busy), target, **{**params, **options})


def effects(s):
    return [(m, p, h) for m, p, h in s.calls if m not in {"PROPFIND", "GET"}]


def test_year_and_month_then_one_create_with_fresh_wire_guards_and_exact_bytes(fixture):
    store, s = fixture
    previous = preview(fixture)
    expected = previous.candidates[0].content
    # Never take a remote path or byte from the passed discovery object.
    previous = replace(previous, candidates=(replace(previous.candidates[0], path="private/path", content=b"wrong"),))
    tags = []
    def witness(state, method, path):
        parent = path.rpartition("/")[0]
        tags.append(f"<{ORIGIN}{PREFIX}{quote(parent, safe='/')}/> ([{state.etag(parent)}])")
        if method == "PUT":
            assert PendingCreates(store.state).get(TARGET) is not None
    s.before_create = witness
    r = ensure(fixture, previous=previous)
    assert (r.status, r.reason, r.put_status) == ("created_verified", "matching_readback", 201), r
    assert [(m, p) for m, p, _ in effects(s)] == [
        ("MKCOL", TASK + "/2024"), ("MKCOL", TASK + "/2024/02"), ("PUT", DESTINATION)]
    assert [h["If"] for _, _, h in effects(s)] == tags
    assert all(h["If-None-Match"] == "*" for _, _, h in effects(s))
    assert s.contents[DESTINATION] == expected and PendingCreates(store.state).get(TARGET) is None
    assert any(m == "GET" and p == DESTINATION and h["If-Match"] == s.etag(p) for m, p, h in s.calls)
    s.calls.clear()
    s.file(DESTINATION, b"---\ntype: task\nstatus: done\n---\nHuman edits.\n")
    assert ensure(fixture, previous=previous).status == "preserved"
    assert not effects(s) and s.contents[DESTINATION].endswith(b"Human edits.\n")


@pytest.mark.parametrize("change", ["disabled", "body_only", "duplicate_uid", "other_destination_conflict"])
def test_changes_between_admission_passes_suppress_all_creates(fixture, change):
    _, s = fixture
    if change == "other_destination_conflict":
        s.file(REG + "/other.md", definition("rct_b"))
        year_month(s)
    n = 0
    def reader(saved, system):
        nonlocal n
        n += 1
        if n == 2:
            if change == "disabled":
                s.file(SOURCE, definition("rct_a", enabled="false"))
            elif change == "body_only":
                s.file(SOURCE, definition("rct_a") + b"edited")
            elif change == "duplicate_uid":
                s.file(REG + "/dup.md", definition("rct_A"))
            else:
                s.file(DESTINATION.replace("rct_a", "rct_b"), b"# Different type")
        return s.inventory_factory(saved, system)
    r = ensure(fixture, read_factory=reader)
    assert r.status in ("blocked", "conflict") and not effects(s) and DESTINATION not in s.contents


def test_change_after_durable_intent_but_before_dispatch_is_read_only(fixture, monkeypatch):
    store, s = fixture
    year_month(s)
    arm = PendingCreates.arm
    def modified(journal, *args):
        r = arm(journal, *args)
        s.file(SOURCE, definition("rct_a", enabled="false"))
        return r
    monkeypatch.setattr(PendingCreates, "arm", modified)
    assert ensure(fixture).status == "unconfirmed"
    assert PendingCreates(store.state).get(TARGET) is not None and not effects(s)
    assert ensure(fixture).reason == "not_observed" and not effects(s)


@pytest.mark.parametrize("change", ["definition", "aba", "new_duplicate", "sibling_epoch", "permission", "rebind"])
def test_qualified_index_condition_closes_last_read_to_put_gap(fixture, change):
    _, s = fixture
    year_month(s)
    def race(state, method, path):
        assert (method, path) == ("PUT", DESTINATION)
        if change == "definition":
            state.file(SOURCE, definition("rct_a", enabled="false"))
        elif change == "aba":
            state.file(SOURCE, definition("rct_a", enabled="false"))
            state.file(SOURCE, definition("rct_a"))
        elif change == "new_duplicate":
            state.file(REG + "/new.md", definition("rct_a"))
        elif change == "permission":
            state.nc.perms[TASK + "/2024/02"] = "RG"
        elif change == "rebind":
            state.nc.nodes[SOURCE] = (6754, False, "")
        else:
            state.file(TASK + "/unrelated.md", b"conservative epoch invalidation")
    s.before_create = race
    r = ensure(fixture)
    assert (r.status, r.put_status) == ("unconfirmed", 412)
    assert DESTINATION not in s.contents and len(effects(s)) == 1
    assert ensure(fixture).status == "unconfirmed" and len(effects(s)) == 1


@pytest.mark.parametrize("response,status", [(412, 412), ("drop", None), (201, 201)])
@pytest.mark.parametrize("remote,verdict", [("matching", "reconciled"), ("different", "conflict"), ("absent", "unconfirmed")])
def test_response_is_not_a_receipt_readback_and_reopen_never_resend(fixture, response, status, remote, verdict):
    store, s = fixture
    year_month(s)
    def result(state, path, body):
        if remote != "absent":
            state.file(path, body if remote == "matching" else b"---\ntype: task\n---\nUser content\n")
        return response
    s.on_put = result
    r = ensure(fixture)
    assert (r.status, r.put_status) == ("created_verified" if status == 201 and remote == "matching" else verdict, status)
    assert len(effects(s)) == 1
    if remote != "absent":
        assert any(m == "GET" and p == DESTINATION and "If-Match" in h for m, p, h in s.calls)
    else:
        put_index = next(i for i, call in enumerate(s.calls) if call[0] == "PUT")
        assert any(m == "PROPFIND" and p == TASK + "/2024/02" and h["Depth"] == "1"
                   for m, p, h in s.calls[put_index + 1:])
    assert (PendingCreates(store.state).get(TARGET) is None) == (remote == "matching")
    restarted = SetupStore(store.state, obscure=lambda _: "encoded")
    r2 = ensure((restarted, s))
    assert r2.status == ("preserved" if remote == "matching" else verdict)
    assert len(effects(s)) == 1


@pytest.mark.parametrize("changed", ["replaced_parent_id", "same_ids_changed_share"])
def test_recovery_refuses_identical_bytes_outside_original_parent_scope(fixture, changed):
    store, s = fixture
    year_month(s)
    expected = preview(fixture).candidates[0].content
    s.on_put = lambda *_: "drop"
    assert ensure(fixture).status == "unconfirmed"
    s.file(DESTINATION, expected)
    if changed == "replaced_parent_id":
        s.nc.nodes[TASK + "/2024/02"] = (77777, True, "")
    else:
        for path, (rid, folder, _) in list(s.nc.nodes.items()):
            if path == VAULT or path.startswith(VAULT + "/"):
                s.nc.nodes[path] = (rid, folder, "shared")
    s.calls.clear()
    result = ensure(fixture)
    assert (result.status, result.reason) == ("unconfirmed", "pending_scope_changed")
    assert not effects(s) and not any(m == "GET" for m, _, _ in s.calls)
    assert PendingCreates(store.state).get(TARGET)


def test_directory_created_before_disable_is_not_compensated(fixture):
    _, s = fixture
    def disable_before_month(state, method, path):
        if method == "MKCOL" and path.endswith("2024/02"):
            state.file(SOURCE, definition("rct_a", enabled="false"))
    s.before_create = disable_before_month
    assert ensure(fixture).status == "blocked"
    assert [(m, p) for m, p, _ in effects(s)] == [("MKCOL", TASK + "/2024"), ("MKCOL", TASK + "/2024/02")]
    assert TASK + "/2024" in s.nc.nodes and TASK + "/2024/02" not in s.nc.nodes


def test_previous_success_is_retained_when_definition_changes_between_occurrences(fixture):
    _, s = fixture
    s.file(SOURCE, definition("rct_a").replace(b"lookahead_days: 0", b"lookahead_days: 1"))
    year_month(s)
    prior = preview(fixture)
    first, second = prior.candidates
    assert ensure(fixture, previous=prior).status == "created_verified"
    s.file(SOURCE, definition("rct_a", enabled="false"))
    s.calls.clear()
    later = ensure(fixture, RecurringTarget(second.uid, second.occurrence), previous=prior)
    assert (later.status, later.reason) == ("blocked", "recurring_inputs_changed")
    assert not effects(s) and s.contents[DESTINATION] == first.content and f"{VAULT}/{second.path}" not in s.contents


def test_concurrent_task_or_user_file_at_destination_never_overwritten(fixture):
    _, s = fixture
    year_month(s)
    human = b"---\ntype: task\n---\nKeep my edits\n"
    s.before_create = lambda state, _method, path: state.file(path, human)
    result = ensure(fixture)
    assert (result.status, result.put_status, s.contents[DESTINATION]) == ("conflict", 412, human)
    assert len(effects(s)) == 1


def test_verified_success_is_not_a_permanent_tombstone(fixture):
    _, s = fixture
    year_month(s)
    assert ensure(fixture).status == "created_verified"
    del s.nc.nodes[DESTINATION]
    del s.contents[DESTINATION]
    assert ensure(fixture).status == "created_verified"
    assert [m for m, _, _ in effects(s)] == ["PUT", "PUT"]


def test_put_readback_change_never_clears_pending(fixture):
    store, s = fixture
    year_month(s)
    def change_after_hash(state, p):
        if p == DESTINATION:
            # Changed epoch during GET, even if the returned bytes still match.
            state.file(REG + "/late.md", definition("rct_off", enabled="false"))
    s.on_get = change_after_hash
    r = ensure(fixture)
    assert (r.status, r.put_status) == ("unconfirmed", 201) and PendingCreates(store.state).get(TARGET)
    s.on_get = None
    assert ensure(fixture).status == "reconciled" and len(effects(s)) == 1


@pytest.mark.parametrize("case", ["disabled", "busy", "read_proof_only", "periodic_scope", "wrong_pin",
                                  "not_due", "expired_date", "readonly_parent", "incomplete_inventory"])
def test_no_create_without_current_plan_and_separate_write_admission(fixture, case):
    _, s = fixture
    opts = {}
    target = TARGET
    if case == "disabled":
        opts["enabled"] = False
    elif case == "busy":
        opts["busy"] = True
    elif case == "read_proof_only":
        opts["proof"] = writer.dav.CURRENT_PROVIDER_PROOF
    elif case == "periodic_scope":
        opts["qualified_scope"] = s.qualification
    elif case == "wrong_pin":
        opts["qualified_scope"] = replace(qualifier(s), root_chain=("wrong",))
    elif case == "not_due":
        target = RecurringTarget("rct_a", date(2027, 1, 1))
    elif case == "expired_date":
        opts["jst_today"] = lambda: date(2024, 3, 1)
    elif case == "readonly_parent":
        s.nc.perms[TASK] = "RG"
    else:
        s.listing_response = lambda p, d, xml: (207, xml.replace(s.nc.row(SOURCE), ""), {}) if p == SUB and d == "1" else (207, xml, {})
    assert ensure(fixture, target, **opts).status in ("blocked", "not_planned")
    assert not effects(s)
    if case in ("disabled", "busy", "read_proof_only", "periodic_scope", "wrong_pin"):
        assert not s.calls


@pytest.mark.parametrize("stage", ["before_put", "after_put"])
def test_process_crash_recovery_never_replays_task(fixture, stage):
    store, s = fixture
    year_month(s)
    script = r"""
import os, sys
sys.path.insert(0, "tests")
from test_recurring_task_create import *
from periodic_dav_fixture import _ServerState
from obsidian_automation.periodic_note_dav import PinnedNoteVault
store = SetupStore(Path(sys.argv[1]), obscure=lambda _: 'encoded')
server = _ServerState()
server._address = sys.argv[2]
scope = PinnedNoteVault(store)
server.qualification = QualifiedRecurringCreateScope(scope.source, scope.container, scope.pin.chain)
def factory(saved, target):
    edge = server.recurring_factory(saved, target)
    send = edge.create_task
    def crash(*args, **kw):
        if sys.argv[3] == 'after_put':
            assert send(*args, **kw) == 201
        os._exit(79)
    edge.create_task = crash
    return edge
ensure((store, server), create_factory=factory)
"""
    result = subprocess.run([sys.executable, "-c", script, str(store.state), s._address, stage],
                            cwd=Path(__file__).resolve().parents[1], env={**os.environ, "PYTHONPATH": "src"},
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == 79, result.stderr
    assert PendingCreates(store.state).get(TARGET)
    # Reconcile the old *intent*, not a new plan even when the source is now disabled.
    s.file(SOURCE, definition("rct_a", enabled="false"))
    calls = len(s.calls)
    assert ensure(fixture, enabled=False).status == "blocked" and len(s.calls) == calls
    r = writer.reconcile_recurring_task(store, FakeFence(), TARGET, proof=VERIFIED, read_factory=s.inventory_factory)
    assert r.status == ("reconciled" if stage == "after_put" else "unconfirmed")
    assert len(effects(s)) == int(stage == "after_put")


def test_explicit_recovery_without_intent_cannot_create(fixture):
    store, s = fixture
    assert writer.reconcile_recurring_task(store, FakeFence(), TARGET, proof=VERIFIED,
                                           read_factory=s.inventory_factory).status == "no_pending"
    assert not s.calls
