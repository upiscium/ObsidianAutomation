"""Read-only subscription previews over the private DAV fixture."""
from contextlib import closing, contextmanager
from datetime import date, timedelta
import json
import re

import pytest

from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.subscription_plans import SubscriptionMonth
from obsidian_automation.periodic_notes import PeriodicTarget
from obsidian_automation.subscription_preview import SubscriptionPreview, SubscriptionPreviewTransport
from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.vault_root_activation import DashboardJobFence
from obsidian_automation.vault_bindings import BINDINGS_FILE
from test_303_v1b2_dav_verifier import VERIFIED
from test_periodic_note_create import DAILY, MONTHLY as PERIODIC_MONTHLY, setup, template_path
from test_subscription_job_dav import NOW
from test_subscription_posting import MONTH, MONTHLY, PARENT, REG, SRC, definition, original, vault


def args(s):
    def read(saved, month, system):
        return SubscriptionPreviewTransport(saved, month, system, connection_factory=s._connect)
    return dict(proof=VERIFIED, clock=lambda: NOW, read_factory=read,
                quote_source=lambda _day: pytest.fail("unexpected FX request"))


@contextmanager
def service(store, s, **kwargs):
    with closing(SnapshotJob(store.state, None)) as owner:
        yield SubscriptionPreview(store, DashboardJobFence(store, snapshot_job=owner),
                                  **{**args(s), **kwargs})


def blocked(result, reason):
    assert result["status"] == "preview_blocked"
    assert result["reason"] == reason
    assert result["monthly_action"] is result["planned_count"] is None
    assert set(result) == {"date_jst", "status", "reason", "monthly_action", "planned_count"}


@pytest.mark.parametrize("existing", [True, False])
def test_preview_plans_existing_or_missing_month_without_mutation(vault, existing):
    store, s = vault
    if not existing:
        del s.nc.nodes[MONTHLY]
        del s.contents[MONTHLY]
        del s.nc.nodes[PARENT]
    # The preview must use the pinned monthly template, not require a Daily template.
    daily_template = template_path(DAILY)
    del s.nc.nodes[daily_template], s.contents[daily_template]
    before_nodes, before_contents = dict(s.nc.nodes), dict(s.contents)
    with service(store, s) as check:
        result = check.observe()
    assert result["date_jst"] == "2025-01-31"
    assert (result["status"], result["reason"], result["monthly_action"]) == (
        "preview_ready", "current_month_planned", "preserve" if existing else "create_if_absent")
    assert result["planned_count"] == 1
    assert (before_nodes, before_contents) == (dict(s.nc.nodes), dict(s.contents))
    assert all(method in ("PROPFIND", "GET") for method, _, _ in s.calls)
    assert not (store.state / "periodic-create.sqlite3").exists()


@pytest.mark.parametrize("target", [PeriodicTarget("monthly",date(2025,1,1)), PeriodicTarget("monthly",date(2024,12,1)),
                                    PeriodicTarget("daily",date(2025,1,31))])
def test_pending_create_veto_is_for_the_current_monthly_only(vault, target):
    store, s = vault
    journal = PendingCreates(store.state)
    pending, _ = journal.arm(target, "1"*64, "2"*64)
    before = (store.state/"periodic-create.sqlite3").read_bytes()
    with service(store, s) as check:
        result = check.observe()
    if target == PeriodicTarget("monthly",date(2025,1,1)):
        blocked(result,"pending_monthly_create_intent")
        assert not s.calls
    else:
        assert result["status"] == "preview_ready" and result["planned_count"] == 1
        assert {m for m,_,_ in s.calls} == {"GET","PROPFIND"}
    assert journal.get(target) == pending and (store.state/"periodic-create.sqlite3").read_bytes() == before


def test_pending_subscription_post_intent_blocks_and_is_not_recovered(vault):
    store, s = vault
    pending, _ = PendingPostings(store.state).arm(MONTH, "1"*64, "2"*64, "3"*64,
                                                  (("4"*64, "5"*64),))
    calls = len(s.calls)
    with service(store, s) as check:
        blocked(check.observe(), "pending_subscription_intent")
    assert PendingPostings(store.state).get(MONTH) == pending
    assert len(s.calls) == calls


def test_auto_fx_requested_once_and_failure_withholds_entire_candidate_list(vault):
    store, s = vault
    s.file(SRC, definition(amount="1.10", other="currency: USD\nexchange_rate_mode: auto\n"))
    seen = []
    with service(store, s, quote_source=lambda day: (seen.append(day), None)[1]) as check:
        blocked(check.observe(), "fx_quote_unavailable")
    assert seen == [NOW.date()]


def test_successful_trial_uses_one_synthetic_quote_only_for_an_unposted_due_usd_key(vault):
    store, s = vault
    s.file(SRC, definition(amount="1.10", other="currency: USD\nexchange_rate_mode: auto\n"))
    seen = []
    def quote(day):
        seen.append(day)
        return {"base":"USD","quote":"JPY","date":"2025-01-30","rate":150.2}
    with service(store,s,quote_source=quote) as preview:
        assert preview.observe() == dict(date_jst="2025-01-31",status="preview_ready",reason="current_month_planned",
                                        monthly_action="preserve",planned_count=1)
        s.file(MONTHLY, original(newline="\n") + b"\n[subscription_key:: svc@2025-01]\n")
        assert preview.observe()["planned_count"] == 0
    assert seen == [NOW.date()] and all(m in ("GET","PROPFIND") for m,_,_ in s.calls)
    assert not (store.state / "periodic-create.sqlite3").exists()


def test_unrelated_month_append_neither_reconciled_nor_used_to_skip_this_month(vault):
    store, s = vault
    journal, earlier = PendingPostings(store.state), SubscriptionMonth("2024-12")
    intent, _ = journal.arm(earlier,"a"*64,"b"*64,"c"*64,(("d"*64,"e"*64),))
    before = (store.state/"periodic-create.sqlite3").read_bytes()
    with service(store,s) as preview:
        assert preview.observe()["planned_count"] == 1
    assert journal.get(earlier) == intent and (store.state/"periodic-create.sqlite3").read_bytes() == before
    assert not any(m not in ("PROPFIND","GET") or earlier.label in path for m,path,_ in s.calls)


@pytest.mark.parametrize("case,reason", [("template","template_revision_mismatch"),("parent","monthly_not_updatable"),
                                          ("file","monthly_not_updatable"),("journal","preview_inputs_changed")])
def test_invalid_prerequisite_or_changed_private_intent_withholds_both_trial_fields(vault,case,reason):
    store,s=vault
    if case in ("template","parent"):
        del s.nc.nodes[MONTHLY],s.contents[MONTHLY]
        if case == "template":
            s.file(template_path(PERIODIC_MONTHLY),b"unreviewed changes")
        else:
            s.nc.perms[PARENT] = "RG"
    elif case == "file":
        s.nc.perms[MONTHLY] = "RG"
    else:
        def install(_,path):
            if path == MONTHLY:
                PendingPostings(store.state).arm(MONTH,"a"*64,"b"*64,"c"*64,(("d"*64,"e"*64),))
        s.on_get=install
    with service(store,s) as preview:
        blocked(preview.observe(),reason)
    assert all(m in ("GET","PROPFIND") for m,_,_ in s.calls)


@pytest.mark.parametrize("change", ["date", "root", "membership"])
def test_input_change_during_fx_withholds_plan(vault, change):
    store, s = vault
    s.file(SRC, definition(amount="1.10", other="currency: USD\nexchange_rate_mode: auto\n"))
    clock = [NOW]

    def quote(_):
        if change == "date":
            clock[0] += timedelta(minutes=1)
        elif change == "root":
            (store.state / BINDINGS_FILE).unlink()
        else:
            s.file(REG + "/new.md", definition("new"))
        return {"base": "USD", "quote": "JPY", "date": "2025-01-30", "rate": 150}

    with service(store, s, clock=lambda: clock[0], quote_source=quote) as check:
        blocked(check.observe(), {"date": "date_changed", "root": "source_unavailable",
                                  "membership": "preview_inputs_changed"}[change])


@pytest.mark.parametrize("problem,reason", [
    ("duplicate", "duplicate_subscription_id"),
    ("ambiguous", "ambiguous_subscription_key"),
    ("unreadable", "inventory_unverified"),
])
def test_bad_inventory_is_all_or_nothing_and_never_discloses_private_values(vault, problem, reason):
    store, s = vault
    if problem == "duplicate":
        s.file(REG + "/other.md", definition("svc", amount="182") + b"\nprivate-value")
    elif problem == "ambiguous":
        s.file(MONTHLY, original(newline="\n") + b"\n[subscription_key:: svc@2025-01]\n"*2)
    else:
        s.listing_response = lambda p, d, xml: (207, re.sub(r"<d:response>.*?</d:response>", "", xml), {}) if p == REG else (207, xml, {})
    with service(store, s) as check:
        result = check.observe()
    blocked(result, reason)
    assert "private-value" not in json.dumps(result)
    assert all(method in ("PROPFIND", "GET") for method, _, _ in s.calls)
