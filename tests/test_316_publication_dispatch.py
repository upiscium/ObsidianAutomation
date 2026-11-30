from obsidian_automation.github_publication_dispatch import PublisherAttempt
from obsidian_automation.github_publication_status import PublicationHistory, RefCheck, project_publication
from datetime import datetime, timezone
import json


BEFORE = "a" * 40
CANDIDATE = "b" * 40
ENV = {
    "GITHUB_REPOSITORY_ID": "123456",
    "GITHUB_RUN_ID": "987654",
    "GITHUB_RUN_ATTEMPT": "2",
}
DESTINATION = b"To git@github.com:upiscium/ObsidianCore.git"


def attempt(env=ENV):
    return PublisherAttempt.from_runner(env)


def report(*, before=BEFORE, candidate=CANDIDATE, reply=b"", ids=ENV):
    return (
        b"OA316-DISPATCH/1\n"
        + ids["GITHUB_REPOSITORY_ID"].encode()
        + b"\n"
        + ids["GITHUB_RUN_ID"].encode()
        + b"\n"
        + ids["GITHUB_RUN_ATTEMPT"].encode()
        + b"\n"
        + before.encode()
        + b"\n"
        + candidate.encode()
        + b"\n"
        + reply
    )


def advance_reply(before=BEFORE, candidate=CANDIDATE):
    return (
        DESTINATION
        + b"\n \t"
        + candidate.encode()
        + b":refs/heads/main\t"
        + before.encode()
        + b".."
        + candidate.encode()
        + b"\nDone\n"
    )


def test_runner_identity_requires_canonical_bounded_positive_decimal_ids():
    assert attempt() is not None
    for key, values in (
        ("GITHUB_REPOSITORY_ID", ("", "0", "01", "+1", "-1", "1x", "1" * 20, str(2**63))),
        ("GITHUB_RUN_ID", ("", "0", "01", "+1", "-1", "1x", "1" * 20, str(2**63))),
        ("GITHUB_RUN_ATTEMPT", ("", "0", "01", "+1", "-1", "1x", "1" * 20, str(2**63))),
    ):
        for value in values:
            bad = dict(ENV)
            bad[key] = value
            assert PublisherAttempt.from_runner(bad) is None
    for key in ENV:
        bad = dict(ENV)
        del bad[key]
        assert PublisherAttempt.from_runner(bad) is None


def test_identity_projection_and_repr_do_not_expose_raw_execution_ids():
    item = attempt()
    now = datetime.now(timezone.utc)
    check = RefCheck(now, CANDIDATE, "matched", item.key, "verified_advance")
    payload = project_publication(PublicationHistory(check,check,check),now=now)
    encoded = json.dumps(payload)
    # A short decimal (e.g. attempt "2") might occur by chance in timestamps
    # or a hash; check structured values, not substrings of random digests.
    assert all(json.dumps(v) not in encoded for v in ENV.values())
    assert item.key not in encoded and item.key not in repr(check) and CANDIDATE not in encoded
    assert "987654" not in repr(item) and len(item.key)==64


def test_identity_mismatch_never_confirms_with_same_ref_pair():
    item = attempt()
    for key in ENV:
        altered = dict(ENV)
        altered[key] = str(int(altered[key]) + 1)
        assert item.compare(report(ids=altered, reply=advance_reply()),
                            before=BEFORE, candidate=CANDIDATE,
                            dispatch="push_returned", outcome="matched") == "unconfirmed"


def test_valid_fast_forward_and_no_change():
    item = attempt()
    assert item.compare(report(reply=advance_reply()), before=BEFORE, candidate=CANDIDATE,
                        dispatch="push_returned", outcome="matched") == "verified_advance"
    assert item.compare(report(before=BEFORE, candidate=BEFORE),
                        before=BEFORE, candidate=BEFORE,
                        dispatch="not_sent", outcome="no_change") == "not_sent"


def test_already_present_is_not_an_advance_and_push_error_ack_is_ambiguous():
    item = attempt()
    already = DESTINATION + b"\n=\t" + CANDIDATE.encode() + b":refs/heads/main\t[up to date]\nDone\n"
    assert item.compare(report(reply=already), before=BEFORE, candidate=CANDIDATE,
                        dispatch="push_returned", outcome="matched") == "already_present"
    assert item.compare(report(reply=advance_reply()), before=BEFORE, candidate=CANDIDATE,
                        dispatch="push_error", outcome="matched") == "unconfirmed"


def test_report_and_porcelain_must_be_exact_and_complete():
    item = attempt()
    valid = advance_reply()
    variants = (
        DESTINATION.replace(b"ObsidianCore", b"OtherRepo") + valid[len(DESTINATION):],
        valid.replace(b"refs/heads/main", b"refs/heads/other"),
        valid.replace(CANDIDATE.encode(), b"b" * 39),
        valid.replace(BEFORE.encode(), b"a" * 39, 1),
        valid.replace(b" \t", b"+\t"),
        valid + DESTINATION + b"\n",
        valid[:-5],
        valid + b"unexpected",
    )
    for reply in variants:
        assert item.compare(report(reply=reply), before=BEFORE, candidate=CANDIDATE,
                            dispatch="push_returned", outcome="matched") == "unconfirmed"
    assert item.compare(report(reply=valid)[:-5], before=BEFORE, candidate=CANDIDATE,
                        dispatch="push_returned", outcome="matched") == "unconfirmed"
    assert item.compare(report(reply=valid) + b"x" * 4096, before=BEFORE, candidate=CANDIDATE,
                        dispatch="push_returned", outcome="matched") == "unconfirmed"
    assert item.compare(b"", before=BEFORE, candidate=CANDIDATE,
                        dispatch="push_returned", outcome="matched") == "unconfirmed"


def test_invalid_input_never_claims_advance():
    item = attempt()
    for kwargs in (
        {"before": "not-an-oid"},
        {"candidate": "not-an-oid"},
        {"before": BEFORE, "candidate": BEFORE},
    ):
        values = {"before": BEFORE, "candidate": CANDIDATE}
        values.update(kwargs)
        result = item.compare(report(), before=values["before"], candidate=values["candidate"],
                              dispatch="push_returned", outcome="matched")
        assert result != "verified_advance"
    assert item.compare(report(), before=BEFORE, candidate=CANDIDATE,
                        dispatch="not_sent", outcome="matched") != "verified_advance"
    assert item.compare(report(), before=BEFORE, candidate=CANDIDATE,
                        dispatch="push_returned", outcome="unmatched") != "verified_advance"
