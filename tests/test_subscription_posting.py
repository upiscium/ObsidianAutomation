"""Enrolled, pinned temporary Vault over Unix HTTP DAV. No live FX, accounts or notes."""
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

import pytest

from obsidian_automation import subscription_posting as writer
from obsidian_automation import vault_bindings
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.subscription_dav import QualifiedSubscriptionScope
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.subscription_plans import REGISTRY_ROOT, SubscriptionMonth
from test_303_v1b2_dav_verifier import ORIGIN, PREFIX, VERIFIED
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import VAULT, setup

DAY = date(2025, 1, 31)
MONTH = SubscriptionMonth("2025-01")
MONTHLY = f"{VAULT}/{MONTH.path}"
PARENT = MONTHLY.rpartition("/")[0]
REG = f"{VAULT}/{REGISTRY_ROOT}"
SUB = REG + "/個人"
SRC = SUB + "/サービス.md"
KEY = b"[subscription_key:: svc@2025-01]"
HEAD = "# 今月の支出".encode()
BULLET = "- [date:: 2025-01-31] [expense:: 120] [cat:: サブスク] [memo:: サービス] [subscription_key:: svc@2025-01]".encode()


def definition(ident="svc", amount="120", other=""):
    return (f"---\ntype: subscription\nsubscription_id: {ident}\nenabled: true\namount: {amount}\n"
            f"start: 2024-01\nbilling_day: 31\n{other}---\n# 元の定義\n").encode()


def original(month=MONTH.label, newline="\r\n"):
    fixture = Path(__file__).parent / "fixtures/periodic_core_templates.json"
    template = json.loads(fixture.read_bytes())["monthly"]
    return newline.join(template).replace("<% tp.file.title %>", month).replace(
        "# 今月の支出", "# 今月の支出" + newline + "- 手入力  ").encode()


@pytest.fixture
def vault(setup):
    store, s = setup
    for p in (VAULT + "/96-Global", REG, SUB, PARENT):
        s.folder(p)
    s.file(SRC, definition())
    s.file(MONTHLY, original())
    s.nc.perms[MONTHLY] = "RGDNVW"
    return store, s


def qualified(s):
    q = s.qualification
    return QualifiedSubscriptionScope(q.source_sha256, q.container_id, q.root_chain)


def post(vault, *, busy=False, **opts):
    store, s = vault
    params = dict(today=DAY, enabled=True, proof=VERIFIED, qualified_scope=qualified(s),
                  read_factory=s.subscription_read_factory, write_factory=s.subscription_write_factory, jst_today=lambda: DAY)
    return writer.post_subscriptions(store, FakeFence(busy), **{**params, **opts})


def recover(vault):
    store, s = vault
    return writer.reconcile_subscription_posting(store, FakeFence(), MONTH, proof=VERIFIED,
                                                 read_factory=s.subscription_read_factory)


def puts(s):
    assert {m for m, _, _ in s.calls} <= {"PROPFIND", "GET", "PUT"}
    return [(p, h) for m, p, h in s.calls if m == "PUT"]


def test_one_guarded_put_then_stable_get_of_exact_core_monthly(vault):
    store, s = vault
    seen = []
    def check(state, path):
        assert PendingPostings(store.state).get(MONTH) is not None
        seen.append((state.etag(path), state.etag(PARENT)))
    s.before_update = check
    r = post(vault)
    assert (r.status, r.verified_count, r.put_status) == ("posted_verified", 1, 204), r
    (path, headers), = puts(s)
    assert path == MONTHLY and headers["If-Match"] == seen[0][0] and headers["If-Match"] != "*"
    assert headers["If"] == f"<{ORIGIN}{PREFIX}{quote(PARENT, safe='/')}/> ([{seen[0][1]}])"
    assert "If-None-Match" not in headers
    expected = original().replace("- 手入力  ".encode(), "- 手入力  ".encode() + b"\r\n\r\n" + BULLET + b"\r\n")
    assert s.contents[MONTHLY] == expected
    index = next(i for i, (m, _, _) in enumerate(s.calls) if m == "PUT")
    assert sum(m == "GET" and p == MONTHLY for m, p, _ in s.calls[:index]) >= 2
    assert any(m == "GET" and p == MONTHLY and h["If-Match"] == s.etag(p) for m, p, h in s.calls[index + 1:])
    assert PendingPostings(store.state).get(MONTH) is None
    assert post(vault).status == "unchanged" and len(puts(s)) == 1


def test_fixture_enforces_file_if_match_even_when_parent_condition_matches(vault):
    store, s = vault
    edge = s.subscription_write_factory(store.load_nextcloud(), MONTH)
    assert edge.put_monthly(b"refused", etag='"stale-file"', parent_tag=s.etag(PARENT), timeout=1) == 412
    assert edge.put_monthly(b"refused", etag=s.etag(MONTHLY), parent_tag='"stale-parent"', timeout=1) == 412
    assert s.contents[MONTHLY] == original()


@pytest.mark.parametrize("edit", ["human_text", "human_posted_one", "everything_posted"])
def test_second_get_replans_against_new_text_and_keys(vault, edit):
    _, s = vault
    s.file(REG + "/B.md", definition("second"))
    n = 0
    human = b"# Human-originated text  \r\n"
    other = b"- [expense:: 999] [subscription_key:: second@2025-01]"
    def reader(saved, month):
        nonlocal n
        n += 1
        if n == 2:
            inserted = human
            if edit != "human_text":
                inserted += other + b"\r\n"
            if edit == "everything_posted":
                inserted += b"- [expense:: 15] " + KEY + b"\r\n"
            s.file(MONTHLY, original() + inserted)
        return s.subscription_read_factory(saved, month)
    r = post(vault, read_factory=reader)
    assert human in s.contents[MONTHLY] and s.contents[MONTHLY].count(KEY) == 1
    assert s.contents[MONTHLY].count(b"[subscription_key:: second@2025-01]") == 1
    if edit != "human_text":
        assert other in s.contents[MONTHLY]
    assert r.status == ("unchanged" if edit == "everything_posted" else "posted_verified")
    assert len(puts(s)) == int(edit != "everything_posted")


def test_newer_human_version_412_readback_then_separate_replan(vault):
    store, s = vault
    edited = original() + b"Newer human memo \r\n"
    s.before_update = lambda state, path: state.file(path, edited)
    first = post(vault)
    assert (first.status, first.put_status, first.verified_count) == ("precondition_failed", 412, 0)
    assert s.contents[MONTHLY] == edited and len(puts(s)) == 1
    assert PendingPostings(store.state).get(MONTH) is None
    s.before_update = None
    fresh = post((SetupStore(store.state, obscure=lambda _: "encoded"), s))
    assert fresh.status == "posted_verified" and len(puts(s)) == 2
    assert puts(s)[0][1]["If-Match"] != puts(s)[1][1]["If-Match"]
    assert s.contents[MONTHLY].endswith(b"Newer human memo \r\n") and s.contents[MONTHLY].count(KEY) == 1
    assert post(vault).status == "unchanged" and len(puts(s)) == 2


@pytest.mark.parametrize("change", ["disabled", "id_collision", "aba", "parent_replaced", "file_replaced"])
def test_remote_change_between_final_check_and_put_cannot_bill(vault, change):
    store, s = vault
    def change_state(state, path):
        if change in ("disabled", "aba"):
            state.file(SRC, definition().replace(b"enabled: true", b"enabled: false"))
            if change == "aba":
                state.file(SRC, definition())
        elif change == "id_collision":
            state.file(REG + "/else.md", definition("svc"))
        else:
            p = path if change == "file_replaced" else PARENT
            state.nc.nodes[p] = (9999, p == PARENT, "")
    s.before_update = change_state
    r = post(vault)
    assert len(puts(s)) == 1 and r.put_status == 412 and r.verified_count == 0 and s.contents[MONTHLY] == original()
    if change.endswith("replaced"):
        assert r.reason == "monthly_identity_changed" and PendingPostings(store.state).get(MONTH)
    else:
        assert r.status == "precondition_failed"


@pytest.mark.parametrize("code", [412, "drop", 503, 204])
@pytest.mark.parametrize("observed", ["exact", "other_edit", "different_amount", "nothing"])
def test_readback_not_response_controls_outcome_and_no_blind_replay(vault, code, observed):
    store, s = vault
    def simulate(state, path, body):
        if observed == "exact":
            state.file(path, body)
        elif observed == "other_edit":
            state.file(path, body + b"\r\nUnrelated hand edit\r\n")
        elif observed == "different_amount":
            state.file(path, body.replace(b"[expense:: 120]", b"[expense:: 121]"))
        return code
    s.on_update = simulate
    r = post(vault)
    assert r.put_status == (None if code == "drop" else code) and len(puts(s)) == 1
    if observed in ("exact", "other_edit"):
        expected = "posted_verified" if code == 204 and observed == "exact" else "reconciled"
        assert (r.status, r.verified_count) == (expected, 1) and s.contents[MONTHLY].count(KEY) == 1
        assert post(vault).status == "unchanged" and len(puts(s)) == 1
    elif observed == "nothing" and code == 412:
        assert r.status == "precondition_failed" and recover(vault).status == "no_pending"
    else:
        expected = "unconfirmed" if observed == "nothing" else "conflict"
        assert (r.status, r.verified_count) == (expected, 0)
        assert PendingPostings(store.state).get(MONTH)
        reopened = SetupStore(store.state, obscure=lambda _: "encoded")
        assert post((reopened, s)).status == expected and len(puts(s)) == 1


def test_partial_batch_is_not_reconciled_from_some_keys(vault):
    store, s = vault
    s.file(REG + "/B.md", definition("second"))
    def partial(state, path, body):
        state.file(path, b"\r\n".join(ln for ln in body.split(b"\r\n") if KEY not in ln))
        return "drop"
    s.on_update = partial
    r = post(vault)
    assert (r.status, r.verified_count) == ("conflict", 0)
    assert recover(vault).status == "conflict" and len(puts(s)) == 1 and PendingPostings(store.state).get(MONTH)


@pytest.mark.parametrize("stage", ["before_put", "after_put"])
def test_real_process_crash_recovers_monthly_without_second_put_or_fx(vault, stage):
    store, s = vault
    script = r"""
import os, sys
sys.path.insert(0, 'tests')
from pathlib import Path
from test_subscription_posting import post, qualified
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.periodic_note_dav import PinnedNoteVault
from obsidian_automation.subscription_dav import QualifiedSubscriptionScope
from periodic_dav_fixture import _ServerState
store = SetupStore(Path(sys.argv[1]), obscure=lambda _: 'encoded')
server = _ServerState()
server._address = sys.argv[2]
scope = PinnedNoteVault(store)
server.qualification = QualifiedSubscriptionScope(scope.source, scope.container, scope.pin.chain)
def factory(saved, month):
    edge = server.subscription_write_factory(saved, month)
    send = edge.put_monthly
    def crash(*a, **kw):
        if sys.argv[3] == 'after_put':
            assert send(*a, **kw) == 204
        os._exit(78)
    edge.put_monthly = crash
    return edge
post((store, server), write_factory=factory)
"""
    result = subprocess.run([sys.executable, "-c", script, str(store.state), s._address, stage],
                            cwd=Path(__file__).resolve().parents[1], env={**os.environ, "PYTHONPATH": "src"},
                            capture_output=True, text=True, timeout=45)
    assert result.returncode == 78, result.stderr
    assert PendingPostings(store.state).get(MONTH)
    calls = len(s.calls)
    s.file(SRC, b"---\ntype: invalid\n---\n")
    assert post(vault, enabled=False).reason == "disabled" and len(s.calls) == calls
    if stage == "after_put":
        s.file(MONTHLY, s.contents[MONTHLY] + b"\r\nHuman post-restart edit\r\n")
    r = recover(vault)
    assert r.status == ("reconciled" if stage == "after_put" else "unconfirmed")
    assert len(puts(s)) == s.contents[MONTHLY].count(KEY) == int(stage == "after_put")
    assert {p for m, p, _ in s.calls[calls:] if m == "GET"} == {MONTHLY}


def test_fx_only_when_missing_then_recheck_with_one_quote(vault):
    _, s = vault
    s.file(SRC, definition(amount="1.10", other="currency: USD\nexchange_rate_mode: auto\n"))
    quotes = []
    def quote_source(day):
        quotes.append(day)
        s.file(MONTHLY, original() + b"Keep edit during FX request\r\n")
        return {"base": "USD", "quote": "JPY", "date": "2025-01-28", "rate": 150.2}
    assert post(vault, quote_source=quote_source).status == "posted_verified"
    assert quotes == [DAY] and b"[expense:: 166]" in s.contents[MONTHLY]
    assert b"[exchange_rate_date:: 2025-01-28]" in s.contents[MONTHLY] and b"Keep edit" in s.contents[MONTHLY]
    assert post(vault, quote_source=lambda _: pytest.fail("existing key revalued")).status == "unchanged"


def test_existing_fx_key_appearing_before_quote_is_never_revalued(vault):
    _, s = vault
    s.file(SRC, definition(amount="7.50", other="currency: USD\nexchange_rate_mode: auto\n"))
    human = original() + b"- [expense:: 740] [exchange_rate_jpy_per_usd:: 102] " + KEY
    n = 0
    def changed(saved, month):
        nonlocal n
        n += 1
        if n == 2:
            s.file(MONTHLY, human)
        return s.subscription_read_factory(saved, month)
    r = post(vault, read_factory=changed, quote_source=lambda _: pytest.fail("key already observed"))
    assert r.status == "unchanged" and n == 2 and not puts(s) and s.contents[MONTHLY] == human


def test_newly_due_entries_in_same_month_only_append_missing_keys(vault):
    _, s = vault
    assert post(vault).verified_count == 1
    s.file(SRC, definition(amount="999999"))
    s.file(REG + "/new.md", definition("new", amount="251"))
    assert post(vault).verified_count == 1 and len(puts(s)) == 2
    after = s.contents[MONTHLY]
    assert after.count(BULLET) == after.count(KEY) == after.count(b"[subscription_key:: new@2025-01]") == 1
    assert b"999999" not in after and b"[expense:: 251]" in after


def test_counted_empty_registry_needs_no_monthly_or_fx(vault):
    _, s = vault
    del s.nc.nodes[SRC]
    del s.nc.nodes[MONTHLY]
    assert post(vault, quote_source=lambda _: pytest.fail("empty registry")).status == "unchanged"
    assert {m for m, _, _ in s.calls} == {"PROPFIND"}
    assert post(vault, automatic=False, target_month=MONTH.label).reason == "empty_manual_batch"
    assert not puts(s)


def test_known_pre_dispatch_change_after_arm_does_not_leave_uncertain_intent(vault, monkeypatch):
    store, s = vault
    arm = PendingPostings.arm
    def change(journal, *args):
        result = arm(journal, *args)
        s.file(MONTHLY, s.contents[MONTHLY] + b"\r\nHuman edit before dispatch\r\n")
        return result
    monkeypatch.setattr(PendingPostings, "arm", change)
    assert post(vault).status == "blocked" and not puts(s)
    assert PendingPostings(store.state).get(MONTH) is None
    assert s.contents[MONTHLY].endswith(b"Human edit before dispatch\r\n")


def test_monthly_over_registry_size_limit_keeps_every_trailing_byte(vault):
    _, s = vault
    suffix = b"\r\n" + (b"Human notes with whitespace  \r\n" * 3500) + b"important ending without EOL"
    s.file(MONTHLY, original() + suffix)
    assert post(vault).status == "posted_verified"
    assert s.contents[MONTHLY].endswith(suffix) and len(puts(s)) == 1


@pytest.mark.parametrize("change", ["new_id_same_bytes", "read_forbidden", "short_body", "unstable_despite_matching_bytes"])
def test_matching_prefix_or_stale_read_is_never_a_success(vault, change):
    store, s = vault
    def during_readback(state, path):
        if path == MONTHLY and len(puts(state)):
            if change == "new_id_same_bytes":
                state.nc.nodes[path] = (90909, False, "")
            elif change == "read_forbidden":
                return 403
            elif change == "short_body":
                return "short_body"
            else:
                state.file(SRC, definition() + b"concurrent edit\n")
    s.on_get = during_readback
    first = post(vault)
    assert (first.status, first.verified_count, first.put_status) == ("unconfirmed", 0, 204)
    assert PendingPostings(store.state).get(MONTH)
    s.on_get = None
    after = recover(vault)
    assert after.status == ("unconfirmed" if change == "new_id_same_bytes" else "reconciled")
    assert s.contents[MONTHLY].count(KEY) == 1 and len(puts(s)) == 1


def test_manual_month_is_explicit_not_an_automatic_backfill(vault):
    _, s = vault
    previous = SubscriptionMonth("2024-12")
    path = VAULT + "/" + previous.path
    s.folder(path.rpartition("/")[0])
    s.file(path, original(previous.label, "\n"))
    s.nc.perms[path] = "RGDNVW"
    assert post(vault, target_month=previous.label).reason == "automatic_month_mismatch"
    r = post(vault, target_month=previous.label, automatic=False)
    assert r.status == "posted_verified" and [p for p, _ in puts(s)] == [path]
    assert b"[subscription_key:: svc@2024-12]" in s.contents[path] and s.contents[MONTHLY] == original()


@pytest.mark.parametrize("problem", ["fx_failure", "read_only", "changed_definition", "missing_registry",
                                     "incomplete_registry", "missing_monthly", "weak_monthly_tag", "wrong_type",
                                     "malformed_key", "role_collision", "unpinned_write", "read_proof", "expired", "busy"])
def test_invalid_scope_inventory_or_batch_never_sends_a_put(vault, problem):
    store, s = vault
    opts = {}
    if problem == "fx_failure":
        s.file(REG + "/foreign.md", definition("usd", amount="9.99", other="currency: USD\nexchange_rate_mode: auto\n"))
        opts["quote_source"] = lambda _: {"base": "USD", "quote": "JPY", "date": "2025-01-10", "rate": 151}
    elif problem == "read_only":
        s.nc.perms[MONTHLY] = "RG"
    elif problem == "changed_definition":
        calls = 0
        def changed(saved, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                s.file(SRC, definition(amount="121"))
            return s.subscription_read_factory(saved, target)
        opts["read_factory"] = changed
    elif problem in ("missing_registry", "missing_monthly"):
        del s.nc.nodes[REG if problem == "missing_registry" else MONTHLY]
    elif problem == "incomplete_registry":
        s.listing_response = lambda p, d, xml: (207, xml.replace(s.nc.row(SRC), ""), {}) if p == SUB and d == "1" else (207, xml, {})
    elif problem == "weak_monthly_tag":
        etag = s.etag
        s.etag = lambda p: "W/" + etag(p) if p == MONTHLY else etag(p)
    elif problem in ("wrong_type", "malformed_key"):
        data = original().replace(b"monthly-review", b"task") if problem == "wrong_type" else original() + b"[subscription_key:: svc"
        s.file(MONTHLY, data)
    elif problem == "role_collision":
        path = store.state / vault_bindings.BINDINGS_FILE
        obj = json.loads(path.read_bytes())
        obj["roles"]["daily"] = REGISTRY_ROOT + "/Journal"
        path.write_text(json.dumps(obj))
    elif problem == "unpinned_write":
        opts["qualified_scope"] = s.qualification  # Daily/Monthly *create* proof is not append authority
    elif problem == "read_proof":
        opts["proof"] = writer.dav.CURRENT_PROVIDER_PROOF
    elif problem == "expired":
        opts["jst_today"] = lambda: date(2025, 2, 1)
    else:
        opts["busy"] = True
    assert post(vault, **opts).status == "blocked" and not puts(s)
    if problem in ("busy", "unpinned_write", "read_proof"):
        assert not s.calls
