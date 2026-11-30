"""Do not promote a label, a status code, or one role's evidence into confirmation of a pair."""
from dataclasses import replace

import pytest

from obsidian_automation.note_requests import RequestsUnavailable
from obsidian_automation.periodic_note_create import ObservedPeriodicFile, PeriodicCreateResult
from obsidian_automation.periodic_requests import role_fields
from test_periodic_note_create import setup
from test_periodic_run_once_http import RID, drain, periodic


SEEN = ObservedPeriodicFile("a"*64, "00000004fixture", '"one"', "b"*64)
CREATED = PeriodicCreateResult("created_verified", "matching_readback", 201, "c"*64, SEEN)


@pytest.mark.parametrize("result", [
    object(), replace(CREATED, observed=None), replace(CREATED, put_status=True),
    replace(CREATED, verified_sha256=None), replace(CREATED, observed=replace(SEEN, etag='W/"weak"')),
    replace(CREATED, observed=replace(SEEN, scope_sha256="")), replace(CREATED, put_status=412),
    replace(CREATED, status="reconciled"), replace(CREATED, reason="secret detail"),
    replace(CREATED, status="preserved", reason="existing_note"),
])
def test_impossible_role_success_becomes_unconfirmed(result):
    assert role_fields(result) == ("unconfirmed", "role_not_confirmed")


def test_independent_observations_do_not_expose_writer_identity_or_credit_reconciliation_as_create():
    assert role_fields(CREATED) == ("created_verified", "matching_readback")
    for code in (None, 412, 503):
        assert role_fields(replace(CREATED, status="reconciled", put_status=code)) == ("reconciled", "matching_readback")
    assert role_fields(PeriodicCreateResult("preserved", "existing_note", observed=SEEN)) == ("preserved", "existing_note")
    assert role_fields(PeriodicCreateResult("blocked", "private folder name")) == ("blocked", "role_not_confirmed")


def test_corrupt_terminal_pair_cannot_be_reused_to_admit_or_claim_success(setup):
    store, s = setup
    with periodic(store, s) as job:
        job.submit_manual(RID)
        drain(job)
        assert job.lookup_manual(RID)["status"] == "confirmed"
        before = len(s.calls)
        with job._owner.db as db:
            db.execute("UPDATE periodic_note_requests SET monthly=NULL WHERE request_id=?", (RID,))
        for path in (job.submit_manual, job.lookup_manual):
            with pytest.raises(RequestsUnavailable):
                path(RID)
        assert len(s.calls) == before
