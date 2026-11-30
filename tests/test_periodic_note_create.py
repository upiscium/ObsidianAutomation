"""Isolated #596: real HTTP wire requests; saved connection/activation and role mapping."""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import quote

import pytest

from obsidian_automation import vault_bindings as bindings
from obsidian_automation import vault_root_activation as activation
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_note_create import ensure_periodic_note
from obsidian_automation.periodic_note_dav import PeriodicVault, QualifiedCreateScope
from obsidian_automation.periodic_notes import PeriodicTarget, plan_periodic_note
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.vault_layout import DEFAULT_ROLE_FOLDERS
from obsidian_automation.vault_root_enrollment import enroll_account
from periodic_dav_fixture import periodic_server
from test_303_v1_a_account_enrollment import EnrollServer
from test_303_v1b2_dav_verifier import ORIGIN, PREFIX, UNPROVEN, oc_id
from test_303_v1d_vault_root_activation import NC, FakeFence, activate


DAILY = PeriodicTarget("daily", date(2024, 2, 29))
MONTHLY = PeriodicTarget("monthly", date(2024, 2, 1))
VAULT = "Selected Vault"
FOLDERS = {"system": DEFAULT_ROLE_FOLDERS["system"], "daily": "Journal", "monthly": "01-MonthlyNote"}


def target_path(target):
    return f"{VAULT}/{FOLDERS[target.role]}/{target.note_path}"


def template_path(target):
    return f"{VAULT}/{FOLDERS['system']}/{target.template_path}"


@pytest.fixture
def setup(tmp_path):
    with periodic_server() as server:
        store = SetupStore(tmp_path, obscure=lambda _: "encoded")
        assert store.save_nextcloud(dict(NC), probed=True)
        assert enroll_account(store, lambda _: EnrollServer())[0] == "enrolled"
        server.folder(VAULT)
        assert activate(store, server.nc, requested=VAULT,
                        expected_leaf_id=oc_id(server.nc.nodes[VAULT][0])).status == "activated"
        server.qualification = QualifiedCreateScope(
            activation._source_digest(store.load_nextcloud()), oc_id(1), (oc_id(server.nc.nodes[VAULT][0]),),
        )
        roles = {**DEFAULT_ROLE_FOLDERS, "daily": FOLDERS["daily"]}
        for folder in [*roles.values(), FOLDERS["monthly"]]:
            server.folder(f"{VAULT}/{folder}")
        path = tmp_path / bindings.BINDINGS_FILE
        path.write_text(json.dumps({
            "version": 1, "roles": roles, "root_pin": [oc_id(server.nc.nodes[VAULT][0])],
            "role_ids": {r: oc_id(server.nc.nodes[f"{VAULT}/{f}"][0]) for r, f in roles.items()},
        }))
        path.chmod(0o600)
        templates = json.loads((Path(__file__).parent / "fixtures/periodic_core_templates.json").read_bytes())
        system = f"{VAULT}/{roles['system']}"
        server.folder(f"{system}/03-template")
        server.folder(f"{system}/03-template/01-note")
        for target in (DAILY, MONTHLY):
            server.file(template_path(target), "\n".join(templates[target.role]).encode())
        yield store, server


def run(store, server, target=DAILY, **kw):
    kw.setdefault("qualified_scope", server.qualification)
    return ensure_periodic_note(store, FakeFence(), target, enabled=True,
                                transport_factory=server.factory, **kw)


def puts(server):
    return [(path, hdr) for method, path, hdr in server.calls if method == "PUT"]


def rendered(server, target):
    return plan_periodic_note(target, observed_kind="absent",
                              read_system_template=lambda _: server.contents[template_path(target)]).content


def test_conditional_transport_over_loopback_tcp():
    with periodic_server(tcp=True) as server:
        parts = target_path(MONTHLY).split("/")
        for n in range(1, len(parts)):
            server.folder("/".join(parts[:n]))
        parent_tag = server.etag("/".join(parts[:-1]))
        dav = server.factory({**NC, "vault_folder": VAULT}, MONTHLY, FOLDERS)
        assert dav.create_note(b"first", parent_tag) == 201
        assert dav.create_note(b"second", parent_tag) == 412
        note = target_path(MONTHLY)
        assert dav.read_file(PREFIX + quote(note), server.etag(note)) == b"first"
        assert [m for m, *_ in server.calls] == ["PUT", "PUT", "GET"]


@pytest.mark.parametrize("target", [DAILY, MONTHLY])
def test_creates_exact_planned_bytes_with_conditional_put_and_readback(setup, target):
    store, server = setup
    result = run(store, server, target)
    assert (result.status, result.reason, result.put_status) == ("created_verified", "matching_readback", 201), result
    note = target_path(target)
    assert server.contents[note] == rendered(server, target)
    assert sha256(server.contents[note]).hexdigest() == result.verified_sha256
    ((destination, headers),) = puts(server)
    assert destination == note and headers["If-None-Match"] == "*"
    assert headers["If"].startswith(f"<{ORIGIN}{PREFIX}Selected%20Vault/")
    assert any(method == "GET" and path == note and hdr.get("If-Match") for method, path, hdr in server.calls)
    assert {method for method, *_ in server.calls} == {"MKCOL", "PROPFIND", "GET", "PUT"}
    assert PendingCreates(store.state).get(target) is None
    # Another tick, after a human edit, is a no-op even if the template drifted.
    server.file(note, b"hand edited, keep it")
    server.file(template_path(target), b"altered")
    server.calls.clear()
    result = run(store, server, target)
    assert result.status == "preserved" and result.verified_sha256 is None
    assert {m for m, *_ in server.calls} == {"PROPFIND"}
    assert server.contents[note] == b"hand edited, keep it"


@pytest.mark.parametrize(("outcome", "observed", "expected"), [
    (412, "matching", "reconciled"), (412, "different", "conflict"), (412, "absent", "unconfirmed"),
    ("drop", "matching", "reconciled"), ("drop", "different", "conflict"), ("drop", "absent", "unconfirmed"),
    (201, "different", "conflict"), (201, "absent", "unconfirmed"), (503, "matching", "reconciled"),
    (409, "absent", "unconfirmed"),
])
def test_a_put_response_is_not_a_verified_create_and_recovery_is_read_only(setup, outcome, observed, expected):
    store, server = setup
    note = target_path(DAILY)

    def ambiguous(s, path, body):
        if observed != "absent":
            s.file(path, body if observed == "matching" else b"concurrent user bytes")
        return outcome

    server.on_put = ambiguous
    result = run(store, server)
    assert result.status == expected
    assert result.put_status == (None if outcome == "drop" else outcome)
    assert len(puts(server)) == 1 and puts(server)[0][1]["If-None-Match"] == "*"
    if observed != "absent":
        assert any(m == "GET" and p == note and h.get("If-Match") for m, p, h in server.calls)
    if observed == "different":
        assert server.contents[note] == b"concurrent user bytes"
    if expected == "reconciled":
        assert result.verified_sha256 == sha256(rendered(server, DAILY)).hexdigest()
        assert PendingCreates(store.state).get(DAILY) is None
    else:
        assert result.verified_sha256 is None
        assert PendingCreates(store.state).get(DAILY) is not None
        # A fresh process/store cannot silently turn a conflict into 'preserved'
        # or retry the PUT. Only a matching readback may resolve the original slot.
        restarted = SetupStore(store.state)
        server.calls.clear()
        assert run(restarted, server).status in ("unconfirmed", "conflict")
        assert {m for m, *_ in server.calls} <= {"GET", "PROPFIND"}
        server.file(note, rendered(server, DAILY))  # authoritative bytes now visible
        assert run(restarted, server).status == "reconciled"
        assert {m for m, *_ in server.calls} <= {"GET", "PROPFIND"}
    assert not any(m == "DELETE" for m, *_ in server.calls)


def test_unavailable_get_never_counts_as_success(setup):
    store, server = setup
    note = target_path(DAILY)
    server.on_get = lambda _, path: 403 if path == note else None
    result = run(store, server)
    assert (result.status, result.put_status, result.verified_sha256) == ("unconfirmed", 201, None)
    server.on_get = None
    assert run(store, server).status == "reconciled"
    assert len(puts(server)) == 1


def test_concurrent_create_at_put_does_not_overwrite_existing_bytes(setup):
    store, server = setup
    note = target_path(DAILY)

    def another_writer(s, method, path):
        if method == "PUT":
            s.file(path, b"concurrent note")

    server.before_create = another_writer
    result = run(store, server)
    assert (result.status, result.put_status, result.verified_sha256) == ("conflict", 412, None)
    assert server.contents[note] == b"concurrent note" and len(puts(server)) == 1


def test_crash_after_arming_but_before_put_stays_read_only(setup, monkeypatch):
    class Crash(BaseException):
        pass

    def no_send(*_):
        raise Crash

    store, server = setup
    with monkeypatch.context() as m:
        m.setattr(PeriodicVault, "create_note", no_send)
        with pytest.raises(Crash):
            run(store, server)
    intent = PendingCreates(store.state).get(DAILY)
    assert intent and not puts(server) and target_path(DAILY) not in server.contents
    server.calls.clear()
    result = run(SetupStore(store.state), server, qualified_scope=None)
    assert (result.status, result.reason) == ("unconfirmed", "not_observed")
    assert PendingCreates(store.state).get(DAILY) == intent
    assert {m for m, *_ in server.calls} == {"PROPFIND"}


def test_crash_after_remote_create_before_receipt_recovers_without_second_put(setup, monkeypatch):
    import obsidian_automation.periodic_note_create as creator

    class Crash(BaseException):
        pass

    def crash(*args):
        raise Crash

    store, server = setup
    with monkeypatch.context() as m:
        m.setattr(creator, "_readback", crash)
        with pytest.raises(Crash):
            run(store, server)
    pending = PendingCreates(store.state).get(DAILY)
    assert pending.content_sha256 == sha256(server.contents[target_path(DAILY)]).hexdigest()
    # No longer need the template to reconcile a possibly committed request.
    server.file(template_path(DAILY), b"changed template")
    assert run(SetupStore(store.state), server).status == "reconciled"
    assert len(puts(server)) == 1


def test_pending_readback_cannot_move_to_identical_bytes_in_a_replaced_directory(setup):
    store, server = setup
    server.on_put = lambda *_: "drop"
    assert run(store, server).status == "unconfirmed"
    note = target_path(DAILY)
    server.nc.nodes[note.rsplit("/", 1)[0]] = (900, True, "")
    server.file(note, rendered(server, DAILY))
    server.calls.clear()
    result = run(SetupStore(store.state), server)
    assert (result.status, result.reason) == ("unconfirmed", "pending_scope_changed")
    assert "GET" not in {m for m, *_ in server.calls} and not puts(server)
    assert PendingCreates(store.state).get(DAILY) is not None


def test_mapping_saved_during_template_read_cannot_redirect_the_write(setup):
    store, server = setup

    def rotate(_, path):
        if path == template_path(DAILY):
            (store.state / bindings.PENDING_FILE).touch(mode=0o600)

    server.on_get = rotate
    assert run(store, server).status == "blocked"
    assert not {m for m, *_ in server.calls}.intersection({"PUT", "MKCOL"})


def test_note_observed_before_arming_needs_no_write_intent_or_body_read(setup):
    store, server = setup
    note = target_path(DAILY)
    data = b"user wrote this before there was any create intent\n"

    def concurrent_note(s, path):
        if path == template_path(DAILY):
            s.folder(f"{VAULT}/Journal/2024")
            s.folder(f"{VAULT}/Journal/2024/02")
            s.file(note, data)

    server.on_get = concurrent_note
    assert run(store, server).status == "preserved"
    assert server.contents[note] == data
    assert PendingCreates(store.state).get(DAILY) is None
    assert not {m for m, *_ in server.calls}.intersection({"PUT", "MKCOL", "DELETE"})
    assert not any(m == "GET" and p == note for m, p, _ in server.calls)


def test_without_mapping_follows_verified_default_role(setup):
    store, server = setup
    (store.state / bindings.BINDINGS_FILE).unlink()  # no #584 record
    server.folder(f"{VAULT}/{DEFAULT_ROLE_FOLDERS['daily']}")
    assert run(store, server).status == "created_verified"
    assert puts(server)[0][0] == f"{VAULT}/{DEFAULT_ROLE_FOLDERS['daily']}/{DAILY.note_path}"


@pytest.mark.parametrize("bad", [
    "no_pin", "pending_activation", "wrong_instance", "replaced_root", "replaced_daily",
    "mapping_pending", "bad_mapping", "monthly_overlap", "mounted_year", "sibling_alias", "template_drift",
    "read_only_folder", "overlong_root_pin", "overlong_date_path",
])
def test_unverified_scope_never_writes(setup, bad):
    store, server = setup
    bp = store.state / activation.BINDING_FILE
    mp = store.state / bindings.BINDINGS_FILE
    if bad == "no_pin":
        bp.unlink()
    elif bad in ("pending_activation", "wrong_instance", "overlong_root_pin"):
        binding = json.loads(bp.read_bytes())
        if bad == "pending_activation":
            binding["outcome"] = "pending_activated"
        elif bad == "wrong_instance":
            binding["current"]["instance_id"] = "foreign01"
        else:
            binding["current"]["chain"].append(oc_id(998))
        bp.write_text(json.dumps(binding))
    elif bad in ("replaced_root", "replaced_daily"):
        path = VAULT if bad == "replaced_root" else f"{VAULT}/Journal"
        server.nc.nodes[path] = (999, True, "")
    elif bad == "mapping_pending":
        (store.state / bindings.PENDING_FILE).touch(mode=0o600)
    elif bad == "bad_mapping":
        mp.write_text("{}")
    elif bad == "monthly_overlap":
        mapping = json.loads(mp.read_bytes())
        mapping["roles"]["ai"] = "01-monthlynote/private"
        mp.write_text(json.dumps(mapping))
    elif bad == "overlong_date_path":
        mapping = json.loads(mp.read_bytes())
        role = "D" * 80  # legal role, but its year/month exceeds the V1 path budget
        path = f"{VAULT}/{role}"
        server.folder(path)
        mapping["roles"]["daily"] = role
        mapping["role_ids"]["daily"] = oc_id(server.nc.nodes[path][0])
        mp.write_text(json.dumps(mapping))
    elif bad == "mounted_year":
        server.nc.nodes[f"{VAULT}/Journal/2024"] = (900, True, "external")
    elif bad == "sibling_alias":
        server.folder(f"{VAULT}/Journal/２０２４")
    elif bad == "read_only_folder":
        server.nc.perms[f"{VAULT}/Journal"] = "R"
    else:
        server.file(template_path(DAILY), b"a different template")
    assert run(store, server).status == "blocked"
    assert not {m for m, *_ in server.calls}.intersection({"PUT", "DELETE", "MKCOL"})


def test_admission_off_busy_or_unproven_performs_no_provider_io(setup):
    store, server = setup
    assert ensure_periodic_note(store, None, DAILY).reason == "disabled"
    assert ensure_periodic_note(store, FakeFence(True), DAILY, enabled=True).reason == "jobs_busy"
    assert run(store, server, proof=UNPROVEN).reason == "provider_unverified"
    assert server.calls == []


@pytest.mark.parametrize("method", ["PUT", "MKCOL"])
@pytest.mark.parametrize("change", ["parent", "ancestor"])
def test_qualified_provider_enforces_parent_at_effect_time(setup, method, change):
    store, server = setup

    def change_incarnation(s, request_method, path):
        if request_method == method:
            parent = path.rpartition("/")[0]
            swapped = parent if change == "parent" else parent.rpartition("/")[0]
            s.nc.nodes[swapped] = (555, True, "")
            s.before_create = None

    server.before_create = change_incarnation
    result = run(store, server)
    assert result.status in ("blocked", "unconfirmed") and result.verified_sha256 is None
    assert target_path(DAILY) not in server.contents
    assert len(puts(server)) == (1 if method == "PUT" else 0)
    if method == "PUT":
        assert result.put_status == 412
    else:
        assert f"{VAULT}/Journal/2024" not in server.nc.nodes


@pytest.mark.parametrize("method", ["PUT", "MKCOL"])
def test_revalidate_ancestry_after_witnessing_the_parent_etag(setup, monkeypatch, method):
    store, server = setup
    role = f"{VAULT}/Journal"
    year, month = role + "/2024", role + "/2024/02"
    server.folder(year)
    if method == "PUT":
        server.folder(month)

    # The immediate parent keeps its ID, but an ancestor changes just before
    # its final listing. Even if that rebind invalidates old ETags, the listing
    # would now return the *new* tag. Revalidate the walk after taking it.
    child = PeriodicVault.child
    changed = []

    def change_before_listing(vault, directory, name):
        if (not changed and ((method == "PUT" and directory.path == month
                              and PendingCreates(store.state).get(DAILY) is not None)
                             or (method == "MKCOL" and directory.path == year
                                 and any(m == "GET" for m, *_ in server.calls)))):
            ancestor = directory.path.rpartition("/")[0]
            server.nc.nodes[ancestor] = (556, True, "")
            changed.append(ancestor)
        return child(vault, directory, name)

    monkeypatch.setattr(PeriodicVault, "child", change_before_listing)
    result = run(store, server)
    assert changed and result.status in ("blocked", "unconfirmed")
    assert not {m for m, *_ in server.calls}.intersection({"PUT", "MKCOL"})
    assert target_path(DAILY) not in server.contents


@pytest.mark.parametrize("qualified", [None, QualifiedCreateScope("wrong", "irrelevant", ())])
def test_verified_readable_vault_is_not_itself_write_authority(setup, qualified):
    store, server = setup
    result = run(store, server, qualified_scope=qualified)
    assert (result.status, result.reason) == ("blocked", "provider_create_unqualified")
    assert not {m for m, *_ in server.calls}.intersection({"PUT", "MKCOL"})
