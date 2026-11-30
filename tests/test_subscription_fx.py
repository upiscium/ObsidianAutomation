from datetime import date
from email.message import Message
import http.client
import socket
import ssl

import pytest

from obsidian_automation import subscription_fx as fx


TODAY = date(2026, 11, 20)


def quote(rate="150.2"):
    return ('{"base":"USD","quote":"JPY","date":"2026-11-20","rate":'
            + rate + '}').encode()


def test_common_decimal_preserved_as_number():
    parsed = fx._parse_quote(quote(), TODAY)
    assert parsed == {"base": "USD", "quote": "JPY", "date": "2026-11-20", "rate": 150.2}


def test_float_rounding_is_rejected():
    with pytest.raises(fx.QuoteError):
        fx._parse_quote(quote("150.20000000000000001"), TODAY)


@pytest.mark.parametrize("raw", [
    b'{"base":"USD","base":"USD","quote":"JPY","date":"2026-11-20","rate":150}',
    b'{"base":"USD","quote":"JPY","date":"2026-11-20","rate":true}',
    quote("NaN"), quote("1e9999"),
    b'{"base":"USD","quote":"JPY","date":"2026-11-21","rate":150}',
    b'{"base":"USD","quote":"JPY","date":"2026-11-01","rate":150}',
    b"x" * (fx._MAX_BODY + 1),
])
def test_invalid_quotes(raw):
    with pytest.raises(fx.QuoteError, match="quote_invalid"):
        fx._parse_quote(raw, TODAY)


class FakeResponse:
    status = 200

    def __init__(self, status=200, body=None, headers=None, fail_read=False):
        self.status = status
        self.body = quote() if body is None else body
        self.headers = Message()
        for key, value in (headers or {}).items():
            for item in value if isinstance(value, list) else [value]:
                self.headers.add_header(key, item)
        if "Content-Type" not in self.headers:
            self.headers["Content-Type"] = "application/json; charset=utf-8"
        if "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(self.body))
        self.reads = 0
        self.fail_read = fail_read
        self.closed = False

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read(self, amount):
        self.reads += 1
        if self.fail_read:
            raise AssertionError("body read forbidden")
        return self.body[:amount]

    def close(self):
        self.closed = True


class FakeConnection:
    response_class = http.client.HTTPResponse

    def __init__(self, response):
        self.response = response
        self.sock = None
        self.closed = False

    def request(self, method, path, headers):
        self.request_args = (method, path, headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


def run_response(monkeypatch, response):
    conn = FakeConnection(response)
    monkeypatch.setattr(fx.http.client, "HTTPSConnection",
                        lambda *a, **kw: conn)
    monkeypatch.setattr(fx.ssl, "create_default_context", lambda: object())
    return conn


def test_fixed_https_no_auth_no_proxy_and_close(monkeypatch):
    response = FakeResponse()
    conn = run_response(monkeypatch, response)
    assert fx._network_quote() == response.body
    assert conn.request_args[0:2] == ("GET", "/v2/rate/usd/jpy")
    assert "Authorization" not in conn.request_args[2]
    assert conn.closed and response.closed


@pytest.mark.parametrize("status", [302, 500])
def test_non_200_never_reads_body(monkeypatch, status):
    response = FakeResponse(status=status, fail_read=True)
    conn = run_response(monkeypatch, response)
    with pytest.raises(fx.QuoteError):
        fx._network_quote()
    assert response.reads == 0 and conn.closed and response.closed


@pytest.mark.parametrize("headers,body", [
    ({"Content-Type": "text/plain"}, quote()),
    ({"Content-Range": "bytes 0-1/2"}, quote()),
    ({"Transfer-Encoding": "chunked"}, quote()),
    ({"Content-Length": ["1", str(len(quote()))]}, quote()),
])
def test_bad_framing_never_reads(monkeypatch, headers, body):
    response = FakeResponse(body=body, headers=headers, fail_read=True)
    run_response(monkeypatch, response)
    with pytest.raises(fx.QuoteError):
        fx._network_quote()
    assert response.reads == 0


def test_short_framed_body_rejected(monkeypatch):
    response = FakeResponse(body=b"x", headers={"Content-Length": "2"})
    run_response(monkeypatch, response)
    with pytest.raises(fx.QuoteError):
        fx._network_quote()


@pytest.mark.parametrize("case", ["complete", "truncated", "duplicate_length", "unframed", "redirect"])
def test_real_http_parser_at_fixed_tls_boundary(monkeypatch, case):
    """Inject only the socket endpoint; exercise real request/response HTTP framing."""
    payload = quote()
    client, peer = socket.socketpair()
    calls = []

    def connect(host, port, *, context, timeout):
        calls.append((host, port))
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED and 0 < timeout <= 5
        conn = http.client.HTTPConnection(host, port=port, timeout=timeout)
        conn.sock = client
        return conn

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    monkeypatch.setattr(fx.http.client, "HTTPSConnection", connect)
    length = f"Content-Length: {len(payload) + int(case == 'truncated')}\r\n".encode()
    headers = length if case not in ("duplicate_length", "unframed") else length * (2 if case == "duplicate_length" else 0)
    start = b"302 Found\r\nLocation: https://elsewhere.invalid/\r\n" if case == "redirect" else b"200 OK\r\n"
    with client, peer:
        peer.settimeout(2)
        peer.sendall(b"HTTP/1.1 " + start + headers + b"Content-Type: application/json\r\nConnection: close\r\n\r\n" + payload)
        peer.shutdown(socket.SHUT_WR)
        if case == "complete":
            assert fx.latest_usd_jpy(TODAY)["rate"] == 150.2
        else:
            with pytest.raises(fx.QuoteError, match="^quote_invalid$"):
                fx.latest_usd_jpy(TODAY)
        request = peer.recv(4096)
        assert calls == [("api.frankfurter.dev", 443)]
        assert request.startswith(b"GET /v2/rate/usd/jpy HTTP/1.1\r\n") and request.endswith(b"\r\n\r\n")
        assert b"Authorization" not in request and b"Cookie" not in request and b"proxy.invalid" not in request
