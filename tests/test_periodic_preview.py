"""Isolated DAV plans only; no writer, no creating/retiring a pending slot, no note-body disclosure."""
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
import re

import pytest

from obsidian_automation.periodic_create_journal import PendingCreates
from obsidian_automation.periodic_preview import PeriodicPreview, PeriodicPreviewTransport
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.subscription_journal import PendingPostings
from obsidian_automation.subscription_plans import SubscriptionMonth
from obsidian_automation.vault_root_activation import DashboardJobFence
from obsidian_automation.vault_bindings import BINDINGS_FILE
from test_303_v1b2_dav_verifier import VERIFIED
from test_periodic_job_dav import FEB29
from test_periodic_note_create import DAILY, MONTHLY, rendered, setup, target_path, template_path


def preview_args(s):
    def read(saved, daily, system, today):
        return PeriodicPreviewTransport(saved, daily, system, today, connection_factory=s._connect)
    return dict(read_factory=read, proof=VERIFIED, clock=lambda: FEB29)


@contextmanager
def service(store, s, **kwargs):
    with closing(SnapshotJob(store.state, None)) as owner:
        yield PeriodicPreview(store, DashboardJobFence(store, snapshot_job=owner), **{**preview_args(s), **kwargs})


def make_dates(s, t):
    parts = target_path(t).split("/")
    for n in range(1, len(parts)):
        s.folder("/".join(parts[:n]))


def assert_blocked(result, reason):
    assert result == dict(version=1, kind="periodic_dry_run", date_jst="2024-02-29", can_execute=False,
                          status="preview_blocked", reason=reason, daily=None, monthly=None)


def test_missing_pair_and_existing_hand_edit_are_only_plans(setup):
    store, s = setup
    before = dict(s.nc.nodes), dict(s.contents)
    journal = store.state / "periodic-create.sqlite3"
    assert not journal.exists()
    with service(store, s) as check:
        assert not s.calls
        result = check.observe()
        assert (result["kind"], result["date_jst"], result["status"], result["reason"], result["can_execute"]) == (
            "periodic_dry_run", "2024-02-29", "preview_ready", "pair_planned", False)
        for target in (DAILY, MONTHLY):
            assert result[target.role] == {
                "action":"create_if_absent", "template_sha256":sha256(s.contents[template_path(target)]).hexdigest(),
                "content_sha256":sha256(rendered(s, target)).hexdigest(),
            }
        assert before == (dict(s.nc.nodes), dict(s.contents))
        writes = [m for m,p,h in s.calls if m not in ("GET","PROPFIND")]
        assert not writes and not journal.exists()
        print(json.dumps({"preview_actions": [result[t.role]["action"] for t in (DAILY, MONTHLY)],
                          "dav_methods": Counter(m for m,_,_ in s.calls), "mutations": len(writes),
                          "intent_db_created": journal.exists()}))
        make_dates(s, DAILY)
        s.file(target_path(DAILY), b"private human edits")
        s.file(template_path(DAILY), b"not used when preserving an existing file")
        s.calls.clear()
        result = check.observe()
        assert result["daily"] == {"action":"preserve", "template_sha256":None, "content_sha256":None}
        assert result["monthly"]["action"] == "create_if_absent" and b"private" not in json.dumps(result).encode()
        assert [p for m,p,h in s.calls if m == "GET"] == [template_path(MONTHLY)]
        assert all(m in ("PROPFIND","GET") for m,p,h in s.calls) and not journal.exists()


@pytest.mark.parametrize("gate", list("AIXLCR"))
def test_every_proof_required_before_any_network_or_journal_io(setup, gate):
    store, s = setup
    with service(store, s, proof=replace(VERIFIED, **{gate:"UNKNOWN"})) as check:
        assert_blocked(check.observe(), "inventory_provider_unverified")
    assert not s.calls and not (store.state / "periodic-create.sqlite3").exists()


def test_one_bad_template_or_destination_refuses_to_publish_partial_plan(setup):
    store, s = setup
    original = s.contents[template_path(MONTHLY)]
    with service(store, s) as check:
        s.file(template_path(MONTHLY), b"replaced by user")
        assert_blocked(check.observe(), "template_revision_mismatch")
        s.file(template_path(MONTHLY), original)
        make_dates(s, MONTHLY)
        s.folder(target_path(MONTHLY))
        assert_blocked(check.observe(), "destination_conflict")
        assert all(m in ("PROPFIND","GET") for m,p,h in s.calls)


@pytest.mark.parametrize("change", ["day","member","mapping","intent"])
def test_change_during_read_never_releases_a_stale_plan(setup, change):
    store, s = setup
    make_dates(s, DAILY)
    clock = [FEB29]
    def alter(_, path):
        if path != template_path(MONTHLY):
            return
        if change == "day":
            clock[0] += timedelta(minutes=1)
        elif change == "member":
            s.file(target_path(DAILY), b"another client")
        elif change == "mapping":
            (store.state / BINDINGS_FILE).unlink()
        else:
            PendingCreates(store.state).arm(DAILY, "a"*64, "b"*64)
    s.on_get = alter
    with service(store, s, clock=lambda: clock[0]) as check:
        r = check.observe()
    assert_blocked(r, {"day":"date_changed","member":"inventory_unverified",
                       "mapping":"source_unavailable","intent":"preview_inputs_changed"}[change])
    assert all(m in ("PROPFIND","GET") for m,p,h in s.calls)
    if change == "intent":
        assert PendingCreates(store.state).get(DAILY)


def test_create_and_posting_intents_remain_untouched(setup):
    store, s = setup
    db = store.state / "periodic-create.sqlite3"
    target = SubscriptionMonth("2024-02")
    posting = PendingPostings(store.state)
    saved, _ = posting.arm(target, "1"*64, "2"*64, "3"*64, (("4"*64,"5"*64),))
    before = db.read_bytes()
    with service(store, s) as check:
        assert_blocked(check.observe(), "monthly_posting_pending")
        assert db.read_bytes() == before and posting.get(target) == saved
        make_dates(s, MONTHLY)
        s.file(target_path(MONTHLY), b"an existing Monthly: preserve; do not inspect posting keys")
        assert check.observe()["monthly"]["action"] == "preserve"
        assert db.read_bytes() == before and not any(m == "GET" and p == target_path(MONTHLY) for m,p,h in s.calls)
        creates = PendingCreates(store.state)
        pending, _ = creates.arm(DAILY,"a"*64,"b"*64)
        before = db.read_bytes()
        calls = len(s.calls)
        assert_blocked(check.observe(),"pending_create_intent")
        assert creates.get(DAILY) == pending and posting.get(target) == saved
        assert db.read_bytes() == before and len(s.calls) == calls


def test_incomplete_listing_is_not_a_missing_daily_and_read_only_parent_is_not_a_create_candidate(setup):
    store, s = setup
    make_dates(s, DAILY)
    path = target_path(DAILY)
    parent = path.rpartition("/")[0]
    s.file(path,b"not absent")
    def omit(folder, depth, xml):
        if folder == parent and depth == "1":
            xml = re.sub(r"<d:response>.*?</d:response>", lambda m: "" if DAILY.title+".md" in m[0] else m[0], xml)
        return 207, xml, {}
    with service(store, s) as check:
        s.listing_response = omit
        assert_blocked(check.observe(), "inventory_unverified")
        s.listing_response = None
        del s.contents[path], s.nc.nodes[path]
        s.nc.perms[parent] = "RG"
        assert_blocked(check.observe(), "role_unavailable")
    assert all(m in ("PROPFIND","GET") for m,p,h in s.calls) and not (store.state / "periodic-create.sqlite3").exists()
