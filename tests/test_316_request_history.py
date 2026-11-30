"""Fixed private correlation, public redaction and fail-closed history limits."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from obsidian_automation.github_status_request_history import (
    MAX_EPISODES, RequestEvent, advance, decode_history, encode_history, project_request_history,
)


BASE = datetime(2026, 10, 1, tzinfo=timezone.utc)
NOW = BASE + timedelta(days=1)
A, B = "a"*64, "b"*64


def observation(key, n, status):
    start = BASE + timedelta(seconds=2*n)
    end = start if status == "started" else start+timedelta(seconds=1)
    return RequestEvent(key, f"{n:032x}", start, end, status)


def attempt(history, key, n, status):
    start = advance(history, observation(key, n, "started"), now=NOW)
    return advance(start, observation(key, n, status), now=NOW)


def test_unrelated_matches_do_not_consume_one_or_multiple_open_episodes():
    history = attempt(None, A, 1, "failed")
    history = attempt(history, B, 2, "failed")
    second = attempt(history, A, 3, "failed")
    history = attempt(second, "d"*64, 4, "verified")
    assert history.episodes == second.episodes
    history = attempt(history, A, 5, "verified")
    view = project_request_history(history, now=NOW)
    assert [ep["phase"] for ep in view["unresolved"]] == ["unresolved"]
    (ep,) = view["recovered"]
    assert ep["first_failed_at"] != ep["last_failed_at"]
    assert ep["last_failed_at"] < ep["last_retry_started_at"] <= ep["recovered_at"]
    assert ep["recovered_at"] == view["last_verified_success_at"]
    history = attempt(history, B, 6, "verified")
    assert decode_history(encode_history(history, now=NOW), now=NOW) == history
    # A later episode for the same immutable request doesn't remove the older recovery.
    history = attempt(history, A, 7, "failed")
    view = project_request_history(history, now=NOW)
    assert len(view["unresolved"]) == 1 and len(view["recovered"]) == 2
    assert all(x not in json.dumps(view) for x in (A,B,history.latest.attempt))


def test_only_matched_start_accepts_terminal_and_replay_is_idempotent():
    fail = attempt(None, A, 1, "failed")
    start = observation(A, 2, "started")
    retry = advance(fail, start, now=NOW)
    assert advance(retry, start, now=NOW) is retry
    assert project_request_history(retry, now=NOW)["unresolved"][0]["phase"] == "retry_started"
    good = observation(A, 2, "verified")
    for invalid in (replace(good,key=B), replace(good,attempt="0"*32),
                    replace(good,started_at=fail.latest.at), replace(good,at=NOW+timedelta(days=1))):
        with pytest.raises(ValueError):
            advance(retry, invalid, now=NOW)
    for missing_start in (None, fail):
        with pytest.raises(ValueError):
            advance(missing_start, good, now=NOW)
    interrupted = advance(retry, observation(B,3,"started"), now=NOW)
    assert interrupted.incomplete
    assert project_request_history(interrupted, now=NOW)["unresolved"][0]["phase"] == "unresolved"
    with pytest.raises(ValueError):
        advance(interrupted, good, now=NOW)


@pytest.mark.parametrize("subsequent,phase", [
    ("unverified","unresolved"), ("no_change","no_change"), ("cas_conflict","rejected"),
    ("authority_rejected","rejected"), ("rejected","rejected"),
])
def test_nonverified_end_does_not_mint_recovery(subsequent,phase):
    fail = attempt(None, A, 1, "failed")
    result = attempt(fail, A, 2, subsequent)
    view = project_request_history(result, now=NOW)
    assert view["unresolved"][0]["phase"] == phase and view["recovered"] == []
    assert view["last_verified_success_at"] is None
    if subsequent != "unverified":
        with pytest.raises(ValueError):
            advance(result, observation(A,3,"started"), now=NOW)


def test_capacity_loss_is_explicit_and_cannot_evict_an_incident_or_proof():
    history = None
    for n in range(1, MAX_EPISODES+1):
        history = attempt(history, f"{n:064x}", n, "failed")
    saved = history.episodes
    history = attempt(history, A, MAX_EPISODES+1, "failed")
    assert history.incomplete is True and history.episodes == saved
    for n in range(1, MAX_EPISODES+1):
        history = attempt(history, f"{n:064x}", MAX_EPISODES+1+n, "verified")
    assert decode_history(encode_history(history, now=NOW), now=NOW) == history
    view = project_request_history(history, now=NOW)
    assert view["coverage"] == "partial" and len(view["recovered"]) == MAX_EPISODES


@pytest.mark.parametrize("malformed", ["foreign_recovery","no_retry","future","wrong_order","noncanonical",
                                       "duplicate","malformed_key","bad_proof_kind"])
def test_corrupt_episode_cannot_publish_a_recovery(malformed):
    h = attempt(attempt(None,A,1,"failed"),A,2,"verified")
    h = attempt(h, B, 3, "verified")  # a more recent verified receipt for ANOTHER request
    raw = encode_history(h, now=NOW)
    obj = json.loads(raw)
    ep = obj["episodes"][0]
    if malformed == "foreign_recovery": ep["recovery_proof"] = obj["last_verified"]
    if malformed == "no_retry": ep["last_retry_started_at"] = None
    if malformed == "future": ep["first_failed_at"] = "9999-12-01T00:00:00.000000Z"
    if malformed == "wrong_order": ep["last_failed_at"] = ep["recovery_proof"]["at"]
    if malformed == "malformed_key": ep["key"] = "https://private.invalid/"
    if malformed == "bad_proof_kind": ep["recovery_proof"]["kind"] = "no_change"
    raw = (json.dumps(obj,sort_keys=True,separators=(",", ":"))+"\n").encode()
    if malformed == "noncanonical": raw += b" "
    if malformed == "duplicate": raw = raw.replace(b'"version":1', b'"version":1,"version":1')
    with pytest.raises(ValueError):
        decode_history(raw, now=NOW)
    assert project_request_history(obj, now=NOW)["recovered"] is None
