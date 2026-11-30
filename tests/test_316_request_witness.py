from __future__ import annotations

from hashlib import sha256
from types import SimpleNamespace

import pytest

from obsidian_automation.github_status_request_witness import (
    PassiveWitness,
    request_key,
)


def test_request_key_binds_destination_account_and_proposal() -> None:
    args = {
        "base_url": "https://dav.example/remote.php/dav/files/writer/",
        "project_path": "10-Project/alpha.md",
        "username": "writer-a",
        "proposal_sha256": "a" * 64,
    }
    first = request_key(**args)
    assert first == request_key(**args)
    assert first != request_key(**{**args, "base_url": "https://other.example/dav/"})
    assert first != request_key(**{**args, "username": "writer-b"})
    assert first != request_key(**{**args, "proposal_sha256": "b" * 64})


def test_request_key_rejects_oversized_or_malformed_binding() -> None:
    args = {
        "base_url": "https://dav.example/dav/",
        "project_path": "alpha.md",
        "username": "writer",
        "proposal_sha256": "a" * 64,
    }
    with pytest.raises(ValueError):
        request_key(**{**args, "username": "x" * 4097})
    with pytest.raises(ValueError):
        request_key(**{**args, "proposal_sha256": "bad"})


def _response(status: int, body: bytes, *, complete: bool | None, etag: str | None = None):
    return SimpleNamespace(status=status, body=body, complete=complete, etag=etag)


def test_passive_witness_accepts_only_own_complete_conditional_put_and_fresh_get(monkeypatch):
    target = "https://dav.example/dav/10-Project/alpha.md"
    proposed = b"updated project bytes"
    digest = sha256(proposed).hexdigest()
    responses = iter(
        (
            _response(200, b"before", complete=True, etag='"v1"'),
            _response(204, b"", complete=True),
            _response(200, proposed, complete=True, etag='"v2"'),
        )
    )
    monkeypatch.setattr(
        "obsidian_automation.github_status_request_witness.DEFAULT_TRANSPORT",
        lambda **kwargs: next(responses),
    )
    witness = PassiveWitness(target_url=target)
    witness(method="GET", target_url=target, body=None)
    witness(method="PUT", target_url=target, body=proposed, headers={"If-Match": '"v1"'})
    witness(method="GET", target_url=target, body=None)
    assert witness.proves_update(sha256(b"before").hexdigest(), digest, "applied")


@pytest.mark.parametrize(
    "initial_complete,final_complete,if_match,target_suffix",
    [(None,True,'"v1"',""), (True,False,'"v1"',""), (True,True,'"wrong"',""), (True,True,'"v1"',"/other")],
)
def test_passive_witness_rejects_incomplete_or_mismatched_update(
    monkeypatch, initial_complete, final_complete, if_match, target_suffix
):
    target = "https://dav.example/dav/10-Project/alpha.md"
    proposed = b"updated project bytes"
    digest = sha256(proposed).hexdigest()
    other_target = target + target_suffix
    responses = iter(
        (
            _response(200, b"before", complete=initial_complete, etag='"v1"'),
            _response(204, b"", complete=None),
            _response(200, proposed, complete=final_complete, etag='"v2"'),
        )
    )
    monkeypatch.setattr(
        "obsidian_automation.github_status_request_witness.DEFAULT_TRANSPORT",
        lambda **kwargs: next(responses),
    )
    witness = PassiveWitness(target_url=target)
    witness(method="GET", target_url=target, body=None)
    witness(method="PUT", target_url=target, body=proposed, headers={"If-Match": if_match})
    witness(method="GET", target_url=other_target, body=None)
    assert not witness.proves_update(sha256(b"before").hexdigest(), digest, "applied")


def test_no_change_requires_one_complete_exact_get_and_no_put(monkeypatch):
    target = "https://dav.example/dav/10-Project/alpha.md"
    content = b"already desired"
    digest = sha256(content).hexdigest()
    monkeypatch.setattr(
        "obsidian_automation.github_status_request_witness.DEFAULT_TRANSPORT",
        lambda **kwargs: _response(200, content, complete=True),
    )
    witness = PassiveWitness(target_url=target)
    witness(method="GET", target_url=target, body=None)
    assert witness.proves_no_change(expected_after_sha256=digest)
    witness(method="GET", target_url=target, body=None)
    assert not witness.proves_no_change(expected_after_sha256=digest)


@pytest.mark.parametrize(
    "content_length,transfer_encoding,expected",
    [("3", None, True), ("4", None, False), ("03", None, False), (None, None, None), ("3", "chunked", None)],
)
def test_real_transport_reports_only_unambiguous_complete_reads(
    monkeypatch, content_length, transfer_encoding, expected
):
    from obsidian_automation import core_promotion_transport as transport

    class Response:
        status = 200

        def read(self, size):
            return b"abc"

        def getheader(self, name):
            return {
                "Content-Length": content_length,
                "Transfer-Encoding": transfer_encoding,
            }.get(name)

    class Connection:
        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(transport, "_connection", lambda *args, **kwargs: Connection())
    result = transport._real_http_request(
        method="GET",
        target_url="https://dav.example/file.md",
        username="writer",
        password="not-recorded",
        observe_framing=True,
    )
    assert result.complete is expected


def test_http_response_completeness_does_not_change_legacy_equality_or_repr():
    from obsidian_automation.core_promotion_transport import HTTPResponse

    legacy = HTTPResponse(200, b"body", '"tag"')
    witnessed = HTTPResponse(200, b"body", '"tag"', complete=False)
    assert legacy == witnessed
    assert "complete" not in repr(witnessed)
