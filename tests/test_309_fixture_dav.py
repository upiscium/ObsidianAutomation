from __future__ import annotations

import http.client
import io

import pytest

from obsidian_automation import rejection_fixture_dav as dav
from obsidian_automation.rejection_check_dav import DAVCheckError


CASE = "a" * 64
INSTANCE = "b" * 64
SCOPE = b"X-OA309-Fixture: " + INSTANCE.encode() + b"\r\n"
PRESENT = (200, SCOPE + b'ETag: "v1"\r\nContent-Length: 2\r\n', b"[]")
ABSENT = (404, SCOPE + b"Content-Length: 0\r\n", b"")
ACK = (204, SCOPE, b"")


@pytest.fixture
def exchange(monkeypatch):
    monkeypatch.setattr(dav, "_require_isolated_fixture", lambda: None)  # in-memory connection only
    def setup(*responses):
        calls, reads, closed = [], [], []
        packets = iter(responses)
        class Connection:
            def __init__(self, host, port, timeout):
                assert (host, port, timeout) == ("127.0.0.1", 1234, 2)
                self.sock = object()
            def request(self, method, path, *, headers):
                calls.append((method, path, headers))
                if method == "DELETE":
                    assert self.auto_open == 0
            def getresponse(self):
                packet = next(packets)
                if packet is None:
                    raise http.client.RemoteDisconnected()
                status, headers, body = packet
                class Socket:
                    def makefile(self, mode):
                        return io.BytesIO(f"HTTP/1.1 {status} Fixture\r\n".encode() + headers + b"\r\n" + body)
                response = http.client.HTTPResponse(Socket())
                response.begin()
                original_read = response.read
                def read(n=-1):
                    reads.append((status, n))
                    return original_read(n)
                monkeypatch.setattr(response, "read", read)
                return response
            def close(self):
                self.sock = None
                closed.append(True)
        monkeypatch.setattr(dav.http.client, "HTTPConnection", Connection)
        return dav.RejectionFixtureDAV(dav.FixtureEndpoint(1234, INSTANCE)), calls, reads, closed
    return setup


def test_get_scopes_exact_request_and_representation(exchange):
    client, calls, reads, _ = exchange(PRESENT)
    assert client.get(generation_id=CASE, stage="input") == (b"[]", '"v1"')
    assert calls == [("GET", f"/__oa309_fixture_v1__/{INSTANCE}/dav/04-AI/00-Input/{CASE}.md",
                      {"X-OA309-Fixture": INSTANCE, "Accept-Encoding": "identity"})]
    assert reads == [(200, 3)]


@pytest.mark.parametrize("headers", [
    b"Content-Length: 0\r\n",
    b"X-OA309-Fixture: "+INSTANCE.encode()+b"\r\nX-OA309-Fixture: "+INSTANCE.encode()+b"\r\nContent-Length: 0\r\n",
    b"X-OA309-Fixture: "+b"c"*64+b"\r\nContent-Length: 0\r\n",
])
def test_404_requires_exact_scope(exchange, headers):
    client, calls, reads, _ = exchange((404, headers, b""))
    with pytest.raises(DAVCheckError):
        client.get(generation_id=CASE, stage="input")
    assert len(calls) == 1 and not reads


def test_qualified_404_is_none(exchange):
    client, _, reads, _ = exchange(ABSENT)
    assert client.get(generation_id=CASE, stage="input") is None
    assert not reads


@pytest.mark.parametrize("port", [True, 0, 65536])
def test_endpoint_invalid_port(port):
    with pytest.raises(DAVCheckError):
        dav.FixtureEndpoint(port, INSTANCE)


@pytest.mark.parametrize("instance", ["A"*64, "z"*64, "short"])
def test_endpoint_invalid_instance(instance):
    with pytest.raises(DAVCheckError):
        dav.FixtureEndpoint(1234, instance)


@pytest.mark.parametrize(("generation", "stage"), [("bad", "input"), (CASE, "review"), (CASE, "completed")])
def test_invalid_target_has_no_request(exchange, generation, stage):
    client, calls, _, _ = exchange()
    with pytest.raises(DAVCheckError):
        with client.checked_target(generation_id=generation, stage=stage, etag='"v1"', original=b"[]"):
            pytest.fail("unexpected send capability")
    assert not calls


@pytest.mark.parametrize("tag", ['W/"weak"', "*", '"a", "b"', "missing"])
def test_invalid_delete_tag_has_no_request(exchange, tag):
    client, calls, _, _ = exchange()
    with pytest.raises(DAVCheckError):
        with client.checked_target(generation_id=CASE, stage="input", etag=tag, original=b"[]"):
            pytest.fail("unexpected send capability")
    assert not calls


@pytest.mark.parametrize("packet", [ACK, (200, SCOPE+b"Content-Length: 0\r\n", b""),
                                    *((code, SCOPE+b"Content-Length: 2\r\n", b"no")
                                      for code in (202, 302, 404, 409, 412, 500))])
def test_one_conditional_request_only_on_qualified_socket(exchange, packet):
    client, calls, reads, closed = exchange(PRESENT, packet)
    with client.checked_target(generation_id=CASE, stage="input", etag='"v1"', original=b"[]") as send:
        assert send() == packet[0]
        with pytest.raises(DAVCheckError, match="not_pinned"):
            send()
    assert [c[0] for c in calls] == ["GET", "DELETE"] and calls[0][1] == calls[1][1]
    assert calls[1][2] == {"If-Match": '"v1"', "X-OA309-Fixture": INSTANCE}
    assert reads == ([(200, 3), (200, 1)] if packet[0] == 200 else [(200, 3)]) and closed == [True]


@pytest.mark.parametrize(("packet","code"), [
    ((200, PRESENT[1]+b"Connection: close\r\n", b"[]"), "not_pinned"), (ABSENT, "unexpected_absence"),
    ((200, PRESENT[1].replace(b'"v1"', b'"v2"'), b"[]"), "etag_changed"),
    ((200, PRESENT[1], b"{}"), "content_changed"), ((200, PRESENT[1], b"["), "representation_unconfirmed"),
    ((200, PRESENT[1].replace(SCOPE, b""), b"[]"), "representation_unconfirmed"),
    ((302, SCOPE+b"Location: /somewhere\r\n", b""), "dav_unavailable"),
])
def test_unqualified_read_or_reconnect_never_mints_send(exchange, packet, code):
    client, calls, _, _ = exchange(packet)
    with pytest.raises(DAVCheckError, match=code):
        with client.checked_target(generation_id=CASE, stage="validation", etag='"v1"', original=b"[]"):
            pytest.fail("read/peer was not eligible")
    assert [c[0] for c in calls] == ["GET"]


def test_disconnect_is_one_request_and_closed(exchange):
    client, calls, _, closed = exchange(PRESENT, None)
    with client.checked_target(generation_id=CASE, stage="input", etag='"v1"', original=b"[]") as send:
        with pytest.raises(DAVCheckError, match="dav_unavailable"):
            send()
    assert [c[0] for c in calls] == ["GET", "DELETE"] and closed == [True]


def test_leaving_read_context_revokes_unused_send(exchange):
    client, calls, _, _ = exchange(PRESENT)
    with client.checked_target(generation_id=CASE, stage="context", etag='"v1"', original=b"[]") as send:
        pass
    with pytest.raises(DAVCheckError, match="not_pinned"):
        send()
    assert [c[0] for c in calls] == ["GET"]


@pytest.mark.parametrize(("mapping", "interfaces"), [
    ("0 0 4294967295\n", [(1, "lo")]),
    ("0 1000 1\n1 100000 65536\n", [(1, "lo"), (2, "eth0")]),
])
def test_non_disposable_runtime_refuses_before_connect(monkeypatch, mapping, interfaces):
    monkeypatch.setattr(dav.Path, "read_text", lambda _path: mapping)
    monkeypatch.setattr(dav.socket, "if_nameindex", lambda: interfaces)
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *a, **kw: pytest.fail("opened connection"))
    client = dav.RejectionFixtureDAV(dav.FixtureEndpoint(1234, INSTANCE))
    with pytest.raises(DAVCheckError, match="isolated_fixture_required"):
        client.get(generation_id=CASE, stage="input")
