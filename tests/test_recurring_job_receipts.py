from obsidian_automation.recurring_batch import RecurringBatchResult
from obsidian_automation.recurring_job import _receipt


def test_complete_receipt_requires_exact_bounded_accounting():
    assert _receipt(RecurringBatchResult("complete", "current_occurrences_checked", 3, 1, 1, 1))[0] == "complete"
    assert _receipt(RecurringBatchResult("complete", "current_occurrences_checked", 3, 1, 0, 1))[0] == "unconfirmed"
    assert _receipt(RecurringBatchResult("complete", "x", True, 1, 1, 1))[0] == "unconfirmed"


def test_recovery_is_readback_only_and_reason_is_redacted():
    r = _receipt(RecurringBatchResult("recovery_only", "secret task UID", None, 0, 0, 2))
    assert r == ("unconfirmed", "recurring_result_unverified", None, 0, 0, 0)
    assert _receipt(RecurringBatchResult("recovery_only", "pending_intents_reconciled", None, 0, 0, 2))[0] == "recovery_only"
    assert _receipt(RecurringBatchResult("recovery_only", "matching_readback", None, 1, 0, 1))[0] == "unconfirmed"


def test_noncomplete_observations_are_not_confirmation():
    for status in ("limited", "blocked", "conflict", "unconfirmed"):
        assert _receipt(RecurringBatchResult(status, "unknown detail", 4, 1, 1, 0))[1] == "recurring_batch_not_confirmed"
    assert _receipt(object())[0] == "unconfirmed"
