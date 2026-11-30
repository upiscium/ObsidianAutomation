"""Read-only #596 inventory: enrolled/activated store and real HTTP over a private socket."""
from datetime import date
from dataclasses import replace
import json
from pathlib import Path

import pytest

from obsidian_automation import recurring_inventory as inventory
from obsidian_automation import recurring_inventory_dav as edge
from obsidian_automation import vault_bindings as bindings
from obsidian_automation import vault_root_activation as activation
from test_303_v1b2_dav_verifier import VERIFIED
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import VAULT, FOLDERS, setup

DAY = date(2024, 2, 29)
TASK = f"{VAULT}/02-Task"
REG = TASK + "/Recurring"
SUB = REG + "/管理"
TEMPLATE = f"{VAULT}/{FOLDERS['system']}/{edge.TEMPLATE}"
DEST = "02-Task/2024/02/20240229-R-rct_a.md"


def definition(uid, *, enabled="true"):
    return (f"---\ntype: recurring-task\nuid: {uid}\ntitle: 月次確認\nenabled: {enabled}\nfrequency: daily\n"
            "anchor: 2024-02-29\ninterval: 1\nlookahead_days: 0\nstart_offset_days:\ndue_offset_days: 1\n"
            "workspace:\nproject:\n---\n# Definition\n").encode()


@pytest.fixture
def fixture(setup):
    store, server = setup
    for p in (TASK, REG, SUB):
        server.folder(p)
    server.file(TEMPLATE, (Path(__file__).parent / "fixtures/recurring_core_task_template.md").read_bytes())
    server.file(SUB + "/原本.md", definition("rct_a"))
    return store, server


def run(fixture, *, proof=VERIFIED, busy=False, previous=None, today=DAY):
    store, server = fixture
    result = inventory.discover_recurring_tasks(store, FakeFence(busy), today=today, previous=previous,
                                                 proof=proof, transport_factory=server.inventory_factory)
    assert {m for m, _, _ in server.calls} <= {"PROPFIND", "GET"}
    assert not (store.state / "periodic-create.sqlite3").exists()
    return result


def year_month(server):
    server.folder(TASK + "/2024")
    server.folder(TASK + "/2024/02")


@pytest.mark.parametrize("absent", ["year", "month", "file"])
def test_nested_census_and_proven_absence(fixture, absent):
    _, s = fixture
    s.file(REG + "/memo.md", b"# Not a definition\n")
    s.file(SUB + "/off.md", definition("rct_off", enabled="false"))
    s.file(SUB + "/asset.png", b"not a note")
    s.file(TASK + "/unrelated.md", b"must never GET this")
    if absent != "year":
        s.folder(TASK + "/2024")
    if absent == "file":
        s.folder(TASK + "/2024/02")
    before = dict(s.contents)
    r = run(fixture)
    assert (r.status, r.reason, r.definition_count) == ("ready", "indexed_inventory_checked", 2)
    assert [(d.path, d.state) for d in r.destinations] == [(DEST, "absent")]
    task, = r.candidates
    assert task.path == DEST and task.source_path == "02-Task/Recurring/管理/原本.md"
    assert b"due: 2024-03-01" in task.content and s.contents == before
    reads = [(p, h) for m, p, h in s.calls if m == "GET"]
    assert {p for p, _ in reads} == {SUB + "/原本.md", REG + "/memo.md", SUB + "/off.md", TEMPLATE}
    assert all(h.get("If-Match") for _, h in reads)


def test_canonical_hand_edit_is_not_a_create_candidate(fixture):
    _, s = fixture
    year_month(s)
    p = f"{VAULT}/{DEST}"
    s.file(p, b"---\ntype: task\nstatus: done\n---\n# Human content, not the planned bytes\n")
    r = run(fixture)
    assert r.status == "ready" and [d.state for d in r.destinations] == ["existing_task"]
    assert not r.candidates and s.contents[p].endswith(b"not the planned bytes\n")


@pytest.mark.parametrize("gate", "AIXLCR")
def test_every_gate_is_required_before_io(fixture, gate):
    r = run(fixture, proof=replace(VERIFIED, **{gate: "UNKNOWN"}))
    assert (r.status, r.reason, r.destinations, r.candidates) == ("blocked", "inventory_provider_unverified", (), ())
    assert not fixture[1].calls


@pytest.mark.parametrize("collision", ["wrong_type", "directory", "broken_frontmatter"])
def test_mixed_absent_existing_and_conflict_never_releases_partial_candidates(fixture, collision):
    _, s = fixture
    year_month(s)
    for uid in ("b", "c"):
        s.file(f"{REG}/{uid}.md", definition("rct_" + uid))
    s.file(f"{VAULT}/{DEST.replace('rct_a', 'rct_b')}", b"---\ntype: 'task'\n---\nhand edited")
    c = f"{VAULT}/{DEST.replace('rct_a', 'rct_c')}"
    if collision == "directory":
        s.folder(c)
    else:
        s.file(c, b"---\ntype: idea\n---\n" if collision == "wrong_type" else b"---\ntype: task\n")
    r = run(fixture)
    assert (r.status, r.definition_count, r.candidates) == ("conflict", 3, ())
    assert [d.state for d in r.destinations] == ["absent", "existing_task", "conflict"]


def test_date_directory_is_a_file_not_absence(fixture):
    fixture[1].file(TASK + "/2024", b"existing member")
    r = run(fixture)
    assert r.status == "conflict" and r.destinations[0].state == "conflict" and not r.candidates


def test_duplicate_in_distinct_subfolder_even_if_disabled(fixture):
    fixture[1].file(REG + "/other.md", definition("rct_A", enabled="false"))
    r = run(fixture)
    assert (r.status, r.reason, r.destinations, r.candidates) == ("blocked", "duplicate_recurring_uid", (), ())
    assert not any("/2024/" in p for _, p, _ in fixture[1].calls)


@pytest.mark.parametrize("problem", ["silent_omission", "zero_counts_missing", "continued_page", "failed_subdir",
                                     "missing_self", "definition_unreadable", "changed_mid_read", "unsupported_yaml",
                                     "over_budget"])
def test_incomplete_inventory_never_even_calls_planner(fixture, problem, monkeypatch):
    _, s = fixture
    def listing(path, depth, xml):
        if path == SUB:
            if problem == "silent_omission" and depth == "1":
                # Well-formed 207 and correct self row, but the file row is missing.
                return 207, xml.replace(s.nc.row(SUB + "/原本.md"), ""), {}
            if problem == "zero_counts_missing" and depth == "0":
                return 207, xml.replace("<nc:contained-folder-count>0</nc:contained-folder-count>", ""), {}
            if problem == "continued_page":
                return 207, xml, {"Link": '<?page=2>; rel="next"'}
            if problem == "failed_subdir":
                return 403, "", {}
            if problem == "missing_self" and depth == "1":
                return 207, xml.replace(s.nc.row(SUB), ""), {}
        return 207, xml, {}
    s.listing_response = listing
    if problem == "definition_unreadable":
        s.on_get = lambda _, p: 403 if p == SUB + "/原本.md" else None
    if problem == "changed_mid_read":
        def new_definition(state, path):
            if path == SUB + "/原本.md":
                state.file(REG + "/late.md", definition("rct_late"))
        s.on_get = new_definition
    if problem == "unsupported_yaml":
        s.file(REG + "/maybe.md", b"---\ntype: &indirect recurring-task\n---\n")
    if problem == "over_budget":
        monkeypatch.setattr(edge, "MAX_DIRS", 3)
    monkeypatch.setattr(inventory, "plan_recurring_tasks", lambda *a, **kw: pytest.fail("partial plan"))
    r = run(fixture)
    assert r.status == "blocked" and r.candidates == r.destinations == () and r.definition_count is None


def test_empty_requires_counted_existing_registry(fixture):
    _, s = fixture
    s.file(SUB + "/原本.md", b"# ordinary note")
    r = run(fixture)
    assert (r.status, r.definition_count, r.destinations) == ("ready", 0, ())
    assert not any(m == "GET" and p == TEMPLATE for m, p, _ in s.calls)
    del s.nc.nodes[REG]
    assert run(fixture).status == "blocked"


def test_both_counts_required_even_for_a_registry_with_zero_dav_children(setup, monkeypatch):
    _, s = setup
    s.folder(TASK)
    s.folder(REG)
    calls = []
    planner = inventory.plan_recurring_tasks
    def observe(defs, **kw):
        calls.append(defs)
        return planner(defs, **kw)
    monkeypatch.setattr(inventory, "plan_recurring_tasks", observe)
    r = run(setup)
    assert (r.status, r.definition_count, r.candidates) == ("ready", 0, ()) and calls == [{}]
    assert {m for m, _, _ in s.calls} == {"PROPFIND"}
    def without_count(path, depth, xml):
        if path == REG and depth == "0":
            xml = xml.replace("<nc:contained-file-count>0</nc:contained-file-count>", "")
        return 207, xml, {}
    s.listing_response = without_count
    denied = run(setup)
    assert (denied.status, denied.definition_count, denied.destinations, denied.candidates) == ("blocked", None, (), ())
    assert calls == [{}]


@pytest.mark.parametrize("problem", ["suspect_extension", "unsafe_name", "source_changed", "read_wrong_media"])
def test_suspect_members_or_changed_scope_never_feed_the_planner(fixture, problem, monkeypatch):
    store, server = fixture
    if problem == "suspect_extension":
        server.file(SUB + "/疑問．ｍｄ", definition("rct_a"))
    elif problem == "unsafe_name":
        server.folder(SUB + "/．．")
    elif problem == "source_changed":
        def rotate(_s, _p):
            (store.state / bindings.PENDING_FILE).write_bytes(b"pending")
        server.on_get = rotate
    else:
        server.get_media = "text/html"
    monkeypatch.setattr(inventory, "plan_recurring_tasks", lambda *a, **kw: pytest.fail("partial plan"))
    r = run(fixture)
    assert (r.status, r.destinations, r.candidates) == ("blocked", (), ())


@pytest.mark.parametrize("problem", ["read_proof_only", "jobs_busy", "unpinned", "alias", "mapping_overlap",
                                     "changed_system", "replaced_root"])
def test_scope_and_proof_cannot_be_inferred_from_a_saved_url(fixture, problem):
    store, s = fixture
    if problem == "read_proof_only":
        r = run(fixture, proof=inventory.dav.CURRENT_PROVIDER_PROOF)
        assert r.reason == "inventory_provider_unverified" and not s.calls
    elif problem == "jobs_busy":
        r = run(fixture, busy=True)
        assert not s.calls
    else:
        if problem == "unpinned":
            (store.state / activation.BINDING_FILE).unlink()
        elif problem == "alias":
            s.nc.nodes[SUB] = (889, True, "external")
        elif problem == "mapping_overlap":
            f = store.state / bindings.BINDINGS_FILE
            mapping = json.loads(f.read_bytes())
            mapping["roles"]["daily"] = "02-Task/Private"
            f.write_text(json.dumps(mapping))
        else:
            s.nc.nodes[VAULT if problem == "replaced_root" else f"{VAULT}/{FOLDERS['system']}"] = (881, True, "")
        r = run(fixture)
    assert r.status == "blocked" and not r.candidates and not r.destinations


def test_destination_read_failure_or_change_aborts_whole_batch(fixture):
    _, s = fixture
    year_month(s)
    p = f"{VAULT}/{DEST}"
    s.file(p, b"---\ntype: task\n---\n")
    s.on_get = lambda _, path: 404 if path == p else None
    r = run(fixture)
    assert (r.status, r.destinations, r.candidates) == ("blocked", (), ())
    def change(state, path):
        if p == path:
            state.file(REG + "/late.md", definition("rct_a"))
    s.on_get = change
    r = run(fixture)
    assert (r.status, r.destinations, r.candidates) == ("blocked", (), ())


@pytest.mark.parametrize("change", ["disabled", "body_only", "recreated", "new_definition", "calendar"])
def test_recheck_rejects_stale_source_even_when_rendered_task_would_be_equal(fixture, change):
    _, server = fixture
    previous = run(fixture)
    assert previous.status == "ready" and len(previous.candidates) == 1
    source = SUB + "/原本.md"
    today = DAY
    if change == "disabled":
        server.file(source, definition("rct_a", enabled="false"))
    elif change == "body_only":
        server.file(source, definition("rct_a") + b"changed human memo\n")
    elif change == "recreated":
        server.nc.nodes[source] = (8765, False, "")
    elif change == "new_definition":
        server.file(REG + "/other.md", definition("rct_b", enabled="false"))
    else:
        today = date(2024, 3, 1)
    r = run(fixture, previous=previous, today=today)
    assert (r.status, r.reason, r.destinations, r.candidates) == ("blocked", "recurring_inputs_changed", (), ())


def test_recheck_uses_fresh_bytes_and_reclassifies_destinations(fixture):
    _, server = fixture
    previous = run(fixture)
    p, = previous.candidates
    # Previous bytes and paths never become inputs to an I/O request or plan.
    altered = replace(previous, candidates=(replace(p, path="do-not-use", content=b"do not use"),))
    again = run(fixture, previous=altered)
    assert again.candidates == (p,) and again.candidates[0] is not p
    year_month(server)
    dest = f"{VAULT}/{DEST}"
    server.file(dest, b"---\ntype: task\n---\ncompleted by a person\n")
    after = run(fixture, previous=previous)
    assert (after.status, after.destinations[0].state, after.candidates) == ("ready", "existing_task", ())
    assert server.contents[dest].endswith(b"completed by a person\n")
