"""Unit tests for BoundedTransport's connection-reset retry (no network)."""

from __future__ import annotations

import logging
import time

import pytest
import requests
from alpaca.common.exceptions import APIError, RetryException
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.enums import AssetStatus

from agentic_trader.transport.alpaca import BoundedStockDataClient, BoundedTradingClient


FAKE_KEY = "fake-key"
FAKE_SECRET = "fake-secret"
FAKE_BASE_URL = "https://example.invalid"


def _make_client() -> BoundedTradingClient:
    # Construction never opens a socket; the SDK only builds a requests.Session.
    return BoundedTradingClient(FAKE_KEY, FAKE_SECRET, url_override=FAKE_BASE_URL, request_timeout=1.0)


def test_get_retries_once_after_connection_error(monkeypatch, caplog):
    client = _make_client()
    calls: list[str] = []

    def fake_parent(self, method, url, opts, retry):
        calls.append(method)
        if len(calls) == 1:
            raise requests.exceptions.ConnectionError("Connection reset by peer")
        return {"ok": True}

    monkeypatch.setattr("agentic_trader.transport.alpaca.TradingClient._one_request", fake_parent)

    observed = []
    with caplog.at_level(logging.INFO), client.observe_responses(lambda page: observed.append(page)):
        result = client._one_request("GET", f"{FAKE_BASE_URL}/v2/calendar", {}, 3)

    assert result == {"ok": True}
    assert calls == ["GET", "GET"]
    assert len(observed) == 1
    assert observed[0].response == {"ok": True}
    assert any(getattr(record, "event", None) == "alpaca_get_connection_retry" for record in caplog.records)


def test_get_propagates_second_connection_error(monkeypatch):
    client = _make_client()
    calls: list[str] = []

    def fake_parent(self, method, url, opts, retry):
        calls.append(method)
        raise requests.exceptions.ConnectionError(f"Connection reset by peer #{len(calls)}")

    monkeypatch.setattr("agentic_trader.transport.alpaca.TradingClient._one_request", fake_parent)

    observed = []
    with (
        pytest.raises(requests.exceptions.ConnectionError, match="#2"),
        client.observe_responses(lambda page: observed.append(page)),
    ):
        client._one_request("GET", f"{FAKE_BASE_URL}/v2/calendar", {}, 3)

    assert calls == ["GET", "GET"]
    assert observed == []


def test_post_connection_error_is_never_retried(monkeypatch):
    client = _make_client()
    calls: list[str] = []

    def fake_parent(self, method, url, opts, retry):
        calls.append(method)
        raise requests.exceptions.ConnectionError("Connection reset by peer")

    monkeypatch.setattr("agentic_trader.transport.alpaca.TradingClient._one_request", fake_parent)

    with pytest.raises(requests.exceptions.ConnectionError):
        client._one_request("POST", f"{FAKE_BASE_URL}/v2/orders", {}, 0)

    assert calls == ["POST"]


@pytest.mark.parametrize(
    "make_exc",
    [
        lambda: requests.exceptions.Timeout("timed out"),
        lambda: APIError("bad request"),
    ],
)
def test_get_non_connection_error_is_never_retried(monkeypatch, make_exc):
    client = _make_client()
    calls: list[str] = []

    def fake_parent(self, method, url, opts, retry):
        calls.append(method)
        raise make_exc()

    monkeypatch.setattr("agentic_trader.transport.alpaca.TradingClient._one_request", fake_parent)

    with pytest.raises(Exception):  # noqa: B017 - either exception type is acceptable here
        client._one_request("GET", f"{FAKE_BASE_URL}/v2/calendar", {}, 3)

    assert calls == ["GET"]


def test_list_us_equity_assets_keeps_exchanges_the_sdk_enum_does_not_know(monkeypatch):
    """TXSE listings (2026-10-20) fail the typed ``get_all_assets`` parse; the raw listing keeps them."""
    seen: list[tuple[str, str, dict]] = []

    def fake_parent(self, method, url, opts, retry):
        seen.append((method, url, dict(opts.get("params", {}))))
        return [
            {
                "id": "a1",
                "symbol": "IBOC",
                "name": "International Bancshares",
                "exchange": "TXSE",
                "status": "active",
                "tradable": True,
                "class": "us_equity",
            },
            {
                "id": "a2",
                "symbol": "AAPL",
                "name": "Apple",
                "exchange": "NASDAQ",
                "status": "active",
                "tradable": True,
                "class": "us_equity",
            },
        ]

    monkeypatch.setattr("agentic_trader.transport.alpaca.TradingClient._one_request", fake_parent)
    client = BoundedTradingClient("key", "secret", paper=True, request_timeout=5.0)
    rows = client.list_us_equity_assets(AssetStatus.ACTIVE)
    assert [row["symbol"] for row in rows] == ["IBOC", "AAPL"]
    assert rows[0]["exchange"] == "TXSE"
    assert len(seen) == 1 and seen[0][0] == "GET" and seen[0][1].endswith("/v2/assets")
    assert seen[0][2] == {"asset_class": "us_equity", "status": "active"}
    assert client.list_us_equity_assets(None) and seen[1][2] == {"asset_class": "us_equity"}


@pytest.mark.parametrize("payload", [{"assets": []}, [{"symbol": "AAPL"}, "junk"], [{"id": "a1", "status": "active"}]])
def test_list_us_equity_assets_rejects_unexpected_payloads(monkeypatch, payload):
    monkeypatch.setattr("agentic_trader.transport.alpaca.TradingClient._one_request", lambda *a, **k: payload)
    client = BoundedTradingClient("key", "secret", paper=True, request_timeout=5.0)
    with pytest.raises(ValueError, match="asset listing"):
        client.list_us_equity_assets(AssetStatus.ACTIVE)


class CountingPacer:
    def __init__(self) -> None:
        self.calls = 0

    def acquire(self) -> None:
        self.calls += 1


def _make_data_client(pacer: CountingPacer | None) -> BoundedStockDataClient:
    return BoundedStockDataClient(FAKE_KEY, FAKE_SECRET, url_override=FAKE_BASE_URL, request_timeout=1.0, pacer=pacer)


_DATA_PARENT = "agentic_trader.transport.alpaca.StockHistoricalDataClient._one_request"


def test_a_paced_get_takes_one_token_per_http_attempt(monkeypatch):
    pacer = CountingPacer()
    client = _make_data_client(pacer)
    monkeypatch.setattr(_DATA_PARENT, lambda self, method, url, opts, retry: {"ok": True})

    assert client._one_request("GET", f"{FAKE_BASE_URL}/v2/stocks/bars", {}, 3) == {"ok": True}
    assert pacer.calls == 1


def test_a_connection_retry_takes_a_second_token(monkeypatch):
    pacer = CountingPacer()
    client = _make_data_client(pacer)
    attempts: list[int] = []

    def fake_parent(self, method, url, opts, retry):
        attempts.append(1)
        if len(attempts) == 1:
            raise requests.exceptions.ConnectionError("Connection reset by peer")
        return {"ok": True}

    monkeypatch.setattr(_DATA_PARENT, fake_parent)

    assert client._one_request("GET", f"{FAKE_BASE_URL}/v2/stocks/bars", {}, 3) == {"ok": True}
    assert pacer.calls == 2


def test_a_mutation_never_takes_a_token(monkeypatch):
    pacer = CountingPacer()
    client = _make_data_client(pacer)
    monkeypatch.setattr(_DATA_PARENT, lambda self, method, url, opts, retry: {"ok": True})

    client._one_request("POST", f"{FAKE_BASE_URL}/v2/x", {}, 3)
    assert pacer.calls == 0


def test_sdk_rate_limit_retries_are_each_paced_and_logged(monkeypatch, caplog):
    pacer = CountingPacer()
    client = _make_data_client(pacer)
    attempts: list[int] = []

    def fake_parent(self, method, url, opts, retry):
        attempts.append(1)
        if len(attempts) <= 2:
            raise RetryException()
        return {"bars": {}, "next_page_token": None}

    monkeypatch.setattr(_DATA_PARENT, fake_parent)
    monkeypatch.setattr("alpaca.common.rest.time.sleep", lambda seconds: None)

    with caplog.at_level(logging.WARNING):
        client.get("/stocks/bars", {"symbols": "SPY"})

    assert pacer.calls == 3
    limited = [r for r in caplog.records if getattr(r, "event", None) == "alpaca_get_rate_limited"]
    assert len(limited) == 2
    assert all(
        "/v2/stocks/bars" in r.getMessage() and "?" not in r.getMessage() and "SPY" not in r.getMessage()
        for r in limited
    )


def _response(status: int, body: bytes, url: str) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = body
    response.url = url
    return response


@pytest.mark.parametrize("status", [429, 504])
def test_the_rate_limit_log_names_the_http_status_the_sdk_retried(monkeypatch, caplog, status):
    # The real SDK raise site: `RetryException` is raised while handling the HTTP error, which carries the status.
    client = _make_data_client(CountingPacer())
    replies = [
        _response(status, b"{}", f"{FAKE_BASE_URL}/v2/stocks/bars"),
        _response(200, b'{"bars": {}, "next_page_token": null}', f"{FAKE_BASE_URL}/v2/stocks/bars"),
    ]
    monkeypatch.setattr(client._session, "request", lambda method, url, **opts: replies.pop(0))
    monkeypatch.setattr("alpaca.common.rest.time.sleep", lambda seconds: None)

    with caplog.at_level(logging.WARNING):
        client.get("/stocks/bars", {"symbols": "SPY"})

    limited = [r for r in caplog.records if getattr(r, "event", None) == "alpaca_get_rate_limited"]
    assert len(limited) == 1
    message = limited[0].getMessage()
    assert f"HTTP {status}" in message and "429/504" not in message
    assert "/v2/stocks/bars" in message and "?" not in message and "SPY" not in message


def test_a_rate_limit_without_an_http_response_keeps_the_retry_codes_in_the_log(monkeypatch, caplog):
    client = _make_data_client(CountingPacer())
    attempts: list[int] = []

    def fake_parent(self, method, url, opts, retry):
        attempts.append(1)
        if len(attempts) == 1:
            raise RetryException()
        return {"bars": {}, "next_page_token": None}

    monkeypatch.setattr(_DATA_PARENT, fake_parent)
    monkeypatch.setattr("alpaca.common.rest.time.sleep", lambda seconds: None)

    with caplog.at_level(logging.WARNING):
        client.get("/stocks/bars", {"symbols": "SPY"})

    limited = [r for r in caplog.records if getattr(r, "event", None) == "alpaca_get_rate_limited"]
    assert len(limited) == 1
    assert "HTTP 429/504" in limited[0].getMessage()


def test_a_429_after_the_last_retry_is_not_logged_as_rate_limited(monkeypatch, caplog):
    pacer = CountingPacer()
    client = _make_data_client(pacer)

    def fake_parent(self, method, url, opts, retry):
        raise APIError("rate limit exceeded")

    monkeypatch.setattr(_DATA_PARENT, fake_parent)

    with caplog.at_level(logging.WARNING), pytest.raises(APIError):
        client._one_request("GET", f"{FAKE_BASE_URL}/v2/stocks/bars", {}, 0)

    assert pacer.calls == 1
    assert not [r for r in caplog.records if getattr(r, "event", None) == "alpaca_get_rate_limited"]


def test_an_unpaced_client_still_works(monkeypatch):
    client = _make_data_client(None)
    monkeypatch.setattr(_DATA_PARENT, lambda self, method, url, opts, retry: {"ok": True})

    assert client._one_request("GET", f"{FAKE_BASE_URL}/v2/stocks/bars", {}, 3) == {"ok": True}
    assert client.pacer is None


def test_every_page_of_a_paginated_bar_read_takes_a_token(monkeypatch):
    # Pins per-page pacing against SDK changes: get_stock_bars follows next_page_token itself.
    pacer = CountingPacer()
    client = _make_data_client(pacer)
    pages = [
        {"bars": {"SPY": []}, "next_page_token": "page-2"},
        {"bars": {"SPY": []}, "next_page_token": None},
    ]
    served: list[dict] = []

    def fake_parent(self, method, url, opts, retry):
        served.append(opts.get("params", {}))
        return pages[len(served) - 1]

    monkeypatch.setattr(_DATA_PARENT, fake_parent)

    client.get_stock_bars(StockBarsRequest(symbol_or_symbols="SPY", timeframe=TimeFrame.Day))

    assert len(served) == 2
    assert pacer.calls == 2


def test_page_evidence_is_timestamped_after_the_pacer_wait(monkeypatch):
    # `requested_at` is the HTTP request's start, not the moment the read queued for a token.
    class SlowPacer:
        def acquire(self) -> None:
            time.sleep(0.3)

    for connection_retry in (False, True):
        client = BoundedStockDataClient(
            FAKE_KEY, FAKE_SECRET, url_override=FAKE_BASE_URL, request_timeout=1.0, pacer=SlowPacer()
        )
        attempts: list[int] = []

        def fake_parent(self, method, url, opts, retry, attempts=attempts, connection_retry=connection_retry):
            attempts.append(1)
            if connection_retry and len(attempts) == 1:
                raise requests.exceptions.ConnectionError("reset")
            return {"ok": True}

        monkeypatch.setattr(_DATA_PARENT, fake_parent)
        pages = []
        with client.observe_responses(pages.append):
            client._one_request("GET", f"{FAKE_BASE_URL}/v2/stocks/bars", {}, 3)

        [page] = pages
        assert (page.received_at - page.requested_at).total_seconds() < 0.2
