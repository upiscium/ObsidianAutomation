"""Current-month prerequisite and posting over the same disposable Unix HTTP DAV."""
from datetime import date
import json

import pytest

from obsidian_automation import vault_bindings
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_note_create import ensure_periodic_note
from obsidian_automation.periodic_notes import PeriodicTarget
from obsidian_automation.snapshot_setup import SetupStore
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.subscription_sync import sync_current_subscriptions
from obsidian_automation.vault_root_dav_verifier import CURRENT_PROVIDER_PROOF
from test_303_v1b2_dav_verifier import VERIFIED
from test_303_v1d_vault_root_activation import FakeFence
from test_periodic_note_create import VAULT, setup
from test_subscription_posting import DAY, KEY, MONTH, MONTHLY, PARENT, REG, SRC, definition, original, qualified, vault

TARGET = PeriodicTarget("monthly", DAY.replace(day=1))


def sync(vault, *, busy=False, **opts):
    store, s = vault
    defaults = dict(today=DAY, enabled=True, proof=VERIFIED, jst_today=lambda: DAY,
                    qualified_scope=qualified(s), create_scope=s.qualification,
                    periodic_factory=s.factory, read_factory=s.subscription_read_factory,
                    write_factory=s.subscription_write_factory)
    return sync_current_subscriptions(store, FakeFence(busy), **{**defaults, **opts})


def effects(s):
    return [(m, p, h) for m, p, h in s.calls if m not in ("GET", "PROPFIND")]


def test_monthly_created_verified_then_appended_once_without_daily_or_other_months(vault):
    store, s = vault
    del s.nc.nodes[MONTHLY], s.nc.nodes[PARENT]
    result = sync(vault)
    assert (result.monthly, result.posting.status, result.posting.verified_count) == (
        "created_verified", "posted_verified", 1), result
    mkdir, create, append = effects(s)
    assert mkdir[:2] == ("MKCOL", PARENT) and create[:2] == append[:2] == ("PUT", MONTHLY)
    assert create[2]["If-None-Match"] == "*" and append[2]["If-Match"] != "*"
    posts = [i for i, (m, _, _) in enumerate(s.calls) if m == "PUT"]
    assert any(m == "GET" and p == MONTHLY for m, p, _ in s.calls[posts[0]+1:posts[1]])
    assert s.contents[MONTHLY].count(KEY) == 1
    assert not PendingCreates(store.state).get(TARGET) and not PendingPostings(store.state).get(MONTH)
    s.calls.clear()
    repeated = sync((SetupStore(store.state), s))
    assert (repeated.monthly, repeated.posting.status, effects(s)) == ("preserved", "unchanged", [])


def test_handoff_pins_identity_but_accepts_hand_edits_and_keys(vault):
    _, s = vault
    s.file(REG + "/another.md", definition("other"))
    manual = original() + b"\r\nMy entry [subscription_key:: other@2025-01]\r\n"

    def after_ensure(saved, target):
        if not any(m == "GET" and p == SRC for m, p, _ in s.calls):
            s.file(MONTHLY, manual)
        return s.subscription_read_factory(saved, target)

    r = sync(vault, create_scope=None, read_factory=after_ensure)
    assert (r.monthly, r.posting.status, r.posting.verified_count) == ("preserved", "posted_verified", 1)
    assert s.contents[MONTHLY].count(KEY) == 1 and s.contents[MONTHLY].endswith(b"My entry [subscription_key:: other@2025-01]\r\n")
    assert len(effects(s)) == 1 and effects(s)[0][2].get("If-Match")


@pytest.mark.parametrize("change", ["file", "year", "monthly_root", "share_boundary"])
def test_replacement_between_monthly_ensure_and_first_billing_read_is_vetoed(vault, change):
    store, s = vault

    def changed(saved, month):
        if change == "share_boundary":
            for path, (rid, directory, _) in list(s.nc.nodes.items()):
                if path == VAULT or path.startswith(VAULT + "/"):
                    s.nc.nodes[path] = rid, directory, "shared"  # unchanged oc:id chain
        else:
            path = {"file": MONTHLY, "year": PARENT, "monthly_root": PARENT.rpartition("/")[0]}[change]
            s.nc.nodes[path] = (9999, path != MONTHLY, "")
        return s.subscription_read_factory(saved, month)

    r = sync(vault, read_factory=changed)
    assert (r.monthly, r.posting.status, r.posting.reason) == ("preserved", "blocked", "monthly_identity_changed")
    assert not PendingPostings(store.state).get(MONTH) and not effects(s) and s.contents[MONTHLY] == original()


@pytest.mark.parametrize("problem", ["disabled", "no_append_authority", "partial_proof", "busy", "expired", "overlap"])
def test_gates_apply_before_even_attempting_the_monthly_prerequisite(vault, problem):
    store, s = vault
    del s.nc.nodes[MONTHLY]
    options = {"disabled": dict(enabled=False), "no_append_authority": dict(qualified_scope=s.qualification),
               "partial_proof": dict(proof=CURRENT_PROVIDER_PROOF), "busy": dict(busy=True),
               "expired": dict(jst_today=lambda: date(2025, 2, 1)), "overlap": {}}[problem]
    if problem == "overlap":
        path = store.state / vault_bindings.BINDINGS_FILE
        record = json.loads(path.read_bytes())
        record["roles"]["daily"] = "96-Global"
        path.write_text(json.dumps(record))
    r = sync(vault, **options)
    assert (r.monthly, r.posting.status) == ("not_attempted", "blocked")
    assert not s.calls and not PendingCreates(store.state).get(TARGET)


@pytest.mark.parametrize("problem", ["unqualified_create", "uncertain_create", "bad_readback", "conflicting_create"])
def test_nonpositive_monthly_never_enters_subscription_registry_or_fx(vault, problem):
    store, s = vault
    del s.nc.nodes[MONTHLY]
    options = {}
    if problem == "unqualified_create":
        options["create_scope"] = qualified(s)
    elif problem == "uncertain_create":
        s.on_put = lambda *_: "drop"
    elif problem == "bad_readback":
        s.on_get = lambda state, path: "short_body" if path == MONTHLY else None
    else:
        def other(s, path, body):
            s.file(path, b"keep this hand edit")
            return 412
        s.on_put = other
    r = sync(vault, quote_source=lambda _: pytest.fail("no FX on a failed prerequisite"), **options)
    assert r.monthly == {"unqualified_create": "blocked", "conflicting_create": "conflict"}.get(problem, "unconfirmed")
    assert r.posting.status == "blocked" and not PendingPostings(store.state).get(MONTH)
    assert all("If-Match" not in h for m, p, h in effects(s))
    assert not any(p.startswith(REG) for m, p, h in s.calls)


@pytest.mark.parametrize("remote", ["still_absent", "replacement", "observed_later"])
def test_unresolved_posting_precedes_monthly_ensure_even_on_restart(vault, remote):
    store, s = vault
    planned = []

    def lose_response(s, path, body):
        planned.append(body)
        return "drop"

    s.on_update = lose_response
    first = sync(vault)
    assert first.posting.status == "unconfirmed" and PendingPostings(store.state).get(MONTH)
    if remote == "still_absent":
        del s.nc.nodes[MONTHLY]
    elif remote == "replacement":
        s.nc.nodes[MONTHLY] = (9999, False, "")
        s.file(MONTHLY, planned[0])
    else:
        s.file(MONTHLY, planned[0] + b"human memo\r\n")
    s.calls.clear()
    result = sync((SetupStore(store.state), s), qualified_scope=None,
                  periodic_factory=lambda *_: pytest.fail("pending: do not ensure/create"),
                  write_factory=lambda *_: pytest.fail("pending: do not plan or send"),
                  quote_source=lambda *_: pytest.fail("pending: do not fetch FX"))
    assert result.monthly == "not_attempted"
    assert result.posting.status == ("reconciled" if remote == "observed_later" else "unconfirmed")
    assert bool(PendingPostings(store.state).get(MONTH)) == (remote != "observed_later")
    assert not effects(s) and not any(p.startswith(REG) for _, p, _ in s.calls)
    if remote == "still_absent":
        # The Periodic Notes scheduler is independent. It may ensure Daily,
        # but must not recreate this Monthly while the append is ambiguous.
        separate = ensure_periodic_note(store, FakeFence(), TARGET, enabled=True,
                                        qualified_scope=s.qualification, transport_factory=s.factory)
        assert separate.reason == "monthly_posting_pending" and not effects(s)


def test_pending_monthly_create_will_not_confirm_bytes_across_a_changed_share(vault):
    store, s = vault
    del s.nc.nodes[MONTHLY]
    s.on_get = lambda state, path: "short_body" if path == MONTHLY else None
    assert sync(vault).monthly == "unconfirmed" and PendingCreates(store.state).get(TARGET)
    for path, (rid, folder, _) in list(s.nc.nodes.items()):
        if path == VAULT or path.startswith(VAULT + "/"):
            s.nc.nodes[path] = rid, folder, "shared"
    s.on_get = None
    s.calls.clear()
    after = sync((SetupStore(store.state), s))
    assert (after.monthly, after.posting.reason) == ("unconfirmed", "monthly_prerequisite_unconfirmed")
    assert PendingCreates(store.state).get(TARGET) and not effects(s)


def test_fx_failure_does_not_undo_verified_monthly_or_pay_jpy_subset(vault):
    store, s = vault
    del s.nc.nodes[MONTHLY]
    s.file(REG + "/usd.md", definition("usd", "1.1", "currency: USD\nexchange_rate_mode: auto\n"))
    asked = []

    def unavailable(day):
        asked.append(day)
        raise OSError("private provider failure")

    r = sync(vault, quote_source=unavailable)
    assert (r.monthly, r.posting.status, r.posting.reason, asked) == (
        "created_verified", "blocked", "fx_quote_unavailable", [DAY])
    assert [(m, p) for m, p, _ in effects(s)] == [("PUT", MONTHLY)]
    assert KEY not in s.contents[MONTHLY] and not PendingPostings(store.state).get(MONTH)
