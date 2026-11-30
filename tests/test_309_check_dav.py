from __future__ import annotations

import http.client
import io

import pytest

from obsidian_automation import rejection_check_dav as dav
from obsidian_automation.rejection_check_dav import DAVCheckError, LoopbackRecheckDAV


CASE = "a" * 64
TAG = b'ETag: "a,b"\r\n'
LENGTH = b"Content-Length: 2\r\n"


@pytest.fixture
def exchange(monkeypatch):
    def setup(headers=TAG+LENGTH, body=b"[]", status=200, allow_read=False):
        requests, reads = [], []
        class Socket:
            def makefile(self, mode):
                return io.BytesIO(f"HTTP/1.1 {status} Fixture\r\n".encode() + headers + b"\r\n" + body)
        response = http.client.HTTPResponse(Socket())
        response.begin()
        read = response.read
        def monitored_read(n=-1):
            assert allow_read and 0 < n <= dav.MAX_MARKDOWN_BYTES + 1, "unqualified body read"
            reads.append(n)
            return read(n)
        monkeypatch.setattr(response, "read", monitored_read)
        class Connection:
            def __init__(self, host, port, timeout):
                assert (host, port) == ("127.0.0.1", 1234) and 0 < timeout <= 5
            def request(self, method, target, *, headers):
                requests.append((method, target, headers))
            def getresponse(self):
                return response
            def close(self):
                pass
        monkeypatch.setattr(dav.http.client, "HTTPConnection", Connection)
        return LoopbackRecheckDAV(1234), requests, reads
    return setup


def test_valid_and_comma_etag(exchange):
    client, req, reads = exchange(allow_read=True)
    assert client.get(generation_id=CASE, stage="input", if_match='"a,b"') == (b"[]", '"a,b"')
    assert req == [("GET", f"/dav/04-AI/00-Input/{CASE}.md", {"Accept-Encoding":"identity","If-Match":'"a,b"'})]
    assert reads == [3]


@pytest.mark.parametrize("tag", ['W/"weak"', '*', '"a", "b"', 'plain', '"\n"', '"'+("x"*255)+'"'])
def test_invalid_if_match(exchange, tag):
    client, req, _ = exchange()
    with pytest.raises(DAVCheckError) as error:
        client.get(generation_id=CASE, stage="input", if_match=tag)
    assert error.value.code == "etag_unqualified" and not req


@pytest.mark.parametrize(("stage", "case"), [("review", CASE), ("input", "wrong"), ("completed", CASE)])
def test_invalid_target_sends_nothing(exchange, stage, case):
    client, req, _ = exchange()
    with pytest.raises(DAVCheckError, match="target_unqualified"):
        client.get(generation_id=case, stage=stage)
    assert not req


@pytest.mark.parametrize("port", [0, -1, 65536, True, "https://anything.invalid"])
def test_no_configurable_address(port):
    with pytest.raises(DAVCheckError):
        LoopbackRecheckDAV(port)


def test_rotation_on_200(exchange):
    client, _, _ = exchange()
    with pytest.raises(DAVCheckError, match="etag_changed"):
        client.get(generation_id=CASE, stage="input", if_match='"old"')


@pytest.mark.parametrize(("status", "code"), [(412,"etag_changed"), (404,"target_missing"),
                                              (302,"dav_unavailable"), (206,"dav_unavailable"), (503,"dav_unavailable")])
def test_rejected_bodies_unread_and_no_redirect(exchange, status, code):
    client, req, reads = exchange(status=status, headers=LENGTH+b"Location: /elsewhere\r\n")
    with pytest.raises(DAVCheckError, match=code):
        client.get(generation_id=CASE, stage="input", if_match='"a,b"')
    assert len(req) == 1 and req[0][0] == "GET" and not reads


@pytest.mark.parametrize("tag", [b"", TAG+TAG, b'ETag: W/"weak"\r\n', b'ETag: *\r\n',
                                 b'ETag: "v1", "v2"\r\n', b'ETag: no-quotes\r\n',
                                 b'ETag: "'+b"x"*255+b'"\r\n'])
def test_require_one_strong_response_validator(exchange, tag):
    client, _, _ = exchange(headers=LENGTH+tag)
    with pytest.raises(DAVCheckError, match="etag_unqualified"):
        client.get(generation_id=CASE, stage="context")


@pytest.mark.parametrize("framing", [b"", LENGTH+LENGTH, b"Content-Length: 2,2\r\n", b"Content-Length: 02\r\n",
                                     b"Content-Length: 524289\r\n", b"Content-Length: "+b"9"*130+b"\r\n",
                                     LENGTH+b"Transfer-Encoding: chunked\r\n", LENGTH+b"Content-Range: bytes 0-1/2\r\n",
                                     LENGTH+b"Content-Encoding: gzip\r\n", LENGTH+b"unparsed line\r\n"])
def test_unqualified_framing_never_reads_body(exchange, framing):
    client, _, _ = exchange(headers=TAG+framing)
    with pytest.raises(DAVCheckError, match="representation_unconfirmed"):
        client.get(generation_id=CASE, stage="validation")


def test_short_read_even_if_all_expected_bytes_have_arrived(exchange):
    client, _, reads = exchange(headers=TAG+b"Content-Length: 9\r\n", body=b"[]", allow_read=True)
    with pytest.raises(DAVCheckError, match="representation_unconfirmed"):
        client.get(generation_id=CASE, stage="generation", if_match='"a,b"')
    assert reads == [10]
