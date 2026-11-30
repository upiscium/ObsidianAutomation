"""Bounded, fixed-endpoint USD/JPY quote lookup for subscription posting."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import http.client
import json
import math
import re
import ssl
import time

from .subscription_rules import parse_quote
from .vault_root_dav_transport import _DeadlineSocket

_HOST = "api.frankfurter.dev"
_PATH = "/v2/rate/usd/jpy"
_TIMEOUT = 5.0
_MAX_BODY = 4096


class QuoteError(ValueError):
    """A sanitized, stable quote failure."""

    def __init__(self):
        super().__init__("quote_invalid")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise QuoteError()
        result[key] = value
    return result


def _reject_constant(_value):
    raise QuoteError()


def _network_quote():
    deadline = time.monotonic() + _TIMEOUT
    conn = None
    response = None
    try:
        conn = http.client.HTTPSConnection(
            _HOST, 443, timeout=_TIMEOUT, context=ssl.create_default_context()
        )
        conn.request("GET", _PATH, headers={
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Connection": "close",
        })
        if conn.sock is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise QuoteError()
            conn.sock.settimeout(remaining)
        response_class = conn.response_class

        def timed_response(sock, *args, **kwargs):
            return response_class(_DeadlineSocket(sock, deadline), *args, **kwargs)

        conn.response_class = timed_response
        response = conn.getresponse()
        if response.status != 200:
            raise QuoteError()
        headers = response.headers
        if (any(len(headers.get_all(name, [])) != 1 for name in ("Content-Type", "Content-Length"))
                or len(headers.get_all("Content-Encoding", [])) > 1):
            raise QuoteError()
        content_type = response.getheader("Content-Type", "")
        if not re.fullmatch(r"application/json(?:\s*;\s*charset=utf-8)?", content_type, re.I):
            raise QuoteError()
        if response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise QuoteError()
        length = response.getheader("Content-Length")
        if (length is None or not length.isascii() or not length.isdecimal()
                or response.getheader("Transfer-Encoding") is not None
                or response.getheader("Content-Range") is not None
                 or not 0 < int(length) <= _MAX_BODY):
            raise QuoteError()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise QuoteError()
        if conn.sock is not None:
            conn.sock.settimeout(remaining)
        body = response.read(_MAX_BODY + 1)
        if len(body) != int(length) or len(body) > _MAX_BODY:
            raise QuoteError()
        return body
    except QuoteError:
        raise
    except Exception:
        raise QuoteError() from None
    finally:
        try:
            if response is not None:
                response.close()
        finally:
            if conn is not None:
                conn.close()


def _parse_quote(raw: bytes, today: date) -> dict:
    if type(raw) is not bytes or len(raw) > _MAX_BODY:
        raise QuoteError()
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=_reject_constant, parse_float=Decimal)
        if type(data) is not dict or set(data) != {"base", "quote", "date", "rate"}:
            raise QuoteError()
        rate = data["rate"]
        if type(rate) is Decimal:
            converted = float(rate)
            if not math.isfinite(converted) or Decimal(str(converted)) != rate:
                raise QuoteError()
            data["rate"] = converted
        result = {"base": data["base"], "quote": data["quote"],
                  "date": data["date"], "rate": data["rate"]}
        parse_quote(result, today=today)
        return result
    except QuoteError:
        raise
    except Exception:
        raise QuoteError() from None


def latest_usd_jpy(today: date) -> dict:
    """Return the latest fresh quote using fixed endpoint and bounded I/O."""
    try:
        if type(today) is not date:
            raise QuoteError()
        return _parse_quote(_network_quote(), today)
    except QuoteError:
        raise
    except Exception:
        raise QuoteError() from None
