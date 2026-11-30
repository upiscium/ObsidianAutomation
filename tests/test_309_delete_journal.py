"""Synthetic-only coverage for the bounded #309 intent journal."""
import os

import pytest

from obsidian_automation.rejection_delete_journal import (
    DeleteIntent, JournalError, load_intent, load_progress, record_absent,
    record_reply, record_start, save_intent,
)
from obsidian_automation.rejection_fixture_dav import FixtureEndpoint
from obsidian_automation.rejection_observer_current import PreflightKey
from obsidian_automation.validation_rejection_cleanup import STAGES


@pytest.fixture
def journal(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


def intent():
    return DeleteIntent(PreflightKey("1" * 64, "2" * 64, "3" * 64),
                        FixtureEndpoint(12345, "4" * 64),
                        tuple((s, f'"etag-{i}"') for i, s in enumerate(STAGES)))


def test_intent_and_progress_roundtrip(journal):
    i = intent()
    save_intent(journal, i)
    assert load_intent(journal, i.key, i.endpoint) == i
    record_start(journal, i, STAGES[0], 1)
    record_reply(journal, i, STAGES[0], 1, 204)
    record_absent(journal, i, STAGES[0], 1, "absent_after_ack")
    assert load_progress(journal, i)[STAGES[0]].replies == (204,)
    assert load_progress(journal, i)[STAGES[0]].settled == "absent_after_ack"


def test_missing_foreign_and_invalid_validator(journal):
    i = intent()
    assert load_intent(journal, i.key, i.endpoint) is None
    save_intent(journal, i)
    with pytest.raises(JournalError):
        load_intent(journal, i.key, FixtureEndpoint(12346, "4" * 64))
    with pytest.raises(JournalError):
        DeleteIntent(i.key, i.endpoint, tuple((s, "W/weak") for s in STAGES))


def test_attempts_are_bounded_and_slots_immutable(journal):
    i = intent()
    save_intent(journal, i)
    with pytest.raises(JournalError):
        record_start(journal, i, STAGES[0], 3)
    with pytest.raises(JournalError):
        record_reply(journal, i, STAGES[0], 1, 199)
    record_start(journal, i, STAGES[0], 1)
    record_reply(journal, i, STAGES[0], 1, 412)
    with pytest.raises(JournalError):
        record_reply(journal, i, STAGES[0], 1, 204)
    assert load_progress(journal, i)[STAGES[0]].replies == (412,)


@pytest.mark.parametrize("problem", ["no_intent", "no_start", "gap", "skipped_stage",
                                     "after_refusal", "after_settlement", "wrong_settlement"])
def test_impossible_or_orphaned_history_is_not_a_replay_grant(journal, problem):
    i = intent()
    if problem != "no_intent":
        save_intent(journal, i)
    if problem == "gap":
        record_start(journal, i, "input", 2)
    elif problem == "no_start":
        record_reply(journal, i, "input", 1, 204)
    elif problem == "skipped_stage":
        record_start(journal, i, "validation", 1)
    else:
        record_start(journal, i, "input", 1)
        if problem == "after_settlement":
            record_reply(journal, i, "input", 1, "unknown")
            record_absent(journal, i, "input", 1, "absent_after_uncertain")
            record_start(journal, i, "input", 2)
        if problem == "after_refusal":
            record_reply(journal, i, "input", 1, 412)
            record_start(journal, i, "input", 2)
        if problem == "wrong_settlement":
            record_reply(journal, i, "input", 1, "unknown")
            record_absent(journal, i, "input", 1, "absent_after_ack")
    with pytest.raises(JournalError):
        if problem == "no_intent":
            save_intent(journal, i)
        else:
            load_progress(journal, i)


def test_slot_cannot_cross_intents_and_same_id_never_rebases(journal):
    a = intent()
    other = DeleteIntent(a.key, a.endpoint, tuple((s, '"new"') for s in STAGES))
    save_intent(journal, a)
    with pytest.raises(JournalError):
        save_intent(journal, other)
    record_start(journal, other, "input", 1)  # simulation of a substituted slot
    with pytest.raises(JournalError):
        load_progress(journal, a)
