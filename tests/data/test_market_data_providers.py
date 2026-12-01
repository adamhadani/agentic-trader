from __future__ import annotations

import time
from datetime import UTC
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from agentic_trader.data.market_data import MarketDataFetcher
from agentic_trader.data.pacing import RequestPacer
from agentic_trader.data.providers import (
    BARS_UNAVAILABLE_ATTR,
    AlpacaDataProvider,
    CompositeMarketDataProvider,
    UnsupportedSymbolError,
    YFinanceDataProvider,
)
from agentic_trader.resilience.fallback import RetryPolicy
from agentic_trader.resilience.reads import BoundedReadExecutor


@pytest.fixture
def mock_alpaca_bars_df() -> pd.DataFrame:
    """Synthetic Alpaca MultiIndex DataFrame."""
    dates = pd.date_range("2026-09-01", periods=5, freq="D", tz=UTC)
    idx = pd.MultiIndex.from_product([["SPY"], dates], names=["symbol", "timestamp"])
    return pd.DataFrame(
        {
            "open": [500.0, 501.0, 502.0, 503.0, 504.0],
            "high": [505.0, 506.0, 507.0, 508.0, 509.0],
            "low": [495.0, 496.0, 497.0, 498.0, 499.0],
            "close": [502.0, 503.0, 504.0, 505.0, 506.0],
            "volume": [10000, 12000, 11000, 13000, 14000],
            "trade_count": [100, 120, 110, 130, 140],
            "vwap": [502.5, 503.5, 504.5, 505.5, 506.5],
        },
        index=idx,
    )


def test_alpaca_provider_supports_symbol():
    provider = AlpacaDataProvider(api_key="test", api_secret="test")
    assert provider.supports_symbol("SPY") is True
    assert provider.supports_symbol("QQQ") is True
    assert provider.supports_symbol("BTC/USD") is True
    assert provider.supports_symbol("/MES") is False
    assert provider.supports_symbol("ES=F") is False


@pytest.mark.parametrize("attribute", ["stock_client", "crypto_client"])
def test_default_alpaca_readers_have_transport_deadlines(attribute):
    provider = AlpacaDataProvider(api_key="fake-key", api_secret="fake-secret", request_timeout=0.25)
    client = getattr(provider, attribute)
    assert client.request_timeout == 0.25


def test_alpaca_provider_unsupported_symbol_raises():
    provider = AlpacaDataProvider(api_key="test", api_secret="test")
    with pytest.raises(UnsupportedSymbolError):
        provider.fetch_bars("/MES", "1d")


def test_alpaca_provider_fetch_bars_standardizes_df(mock_alpaca_bars_df):
    mock_client = MagicMock()
    mock_bar_set = MagicMock()
    mock_bar_set.df = mock_alpaca_bars_df
    mock_client.get_stock_bars.return_value = mock_bar_set

    provider = AlpacaDataProvider(stock_client=mock_client)
    df = provider.fetch_bars("SPY", "1d", period="5d")

    assert not df.empty
    assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert len(df) == 5
    assert df["Close"].iloc[-1] == 506.0
    assert not isinstance(df.index, pd.MultiIndex)
    assert df.attrs["source_quality"] == {
        "version": "bar_source_quality_v1",
        "raw_rows": None,
        "parsed_rows": 5,
        "normalized_rows": 5,
        "sdk_omitted_rows": None,
        "normalization_dropped_rows": 0,
    }


def test_alpaca_provider_fetch_latest_price():
    mock_client = MagicMock()
    mock_trade = MagicMock()
    mock_trade.price = 505.25
    mock_client.get_stock_latest_trade.return_value = {"SPY": mock_trade}

    provider = AlpacaDataProvider(stock_client=mock_client)
    price = provider.fetch_latest_price("SPY")
    assert price == 505.25


def test_yfinance_provider_fetch_bars():
    provider = YFinanceDataProvider()
    dates = pd.date_range("2026-09-01", periods=5, freq="D")
    sample_df = pd.DataFrame(
        {
            "Open": [500.0, 501.0, 502.0, 503.0, 504.0],
            "High": [505.0, 506.0, 507.0, 508.0, 509.0],
            "Low": [495.0, 496.0, 497.0, 498.0, 499.0],
            "Close": [502.0, 503.0, 504.0, 505.0, 506.0],
            "Volume": [10000, 12000, 11000, 13000, 14000],
        },
        index=dates,
    )

    with patch("agentic_trader.data.providers.yf.download", return_value=sample_df):
        df = provider.fetch_bars("/MES", "1d")
        assert not df.empty
        assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert df["Close"].iloc[-1] == 506.0


def _frame() -> pd.DataFrame:
    dates = pd.date_range("2026-09-01", periods=5, freq="D")
    return pd.DataFrame(
        {
            "Open": [500.0, 501.0, 502.0, 503.0, 504.0],
            "High": [505.0, 506.0, 507.0, 508.0, 509.0],
            "Low": [495.0, 496.0, 497.0, 498.0, 499.0],
            "Close": [502.0, 503.0, 504.0, 505.0, 506.0],
            "Volume": [10000, 12000, 11000, 13000, 14000],
        },
        index=dates,
    )


def _mock_provider(name: str) -> MagicMock:
    provider = MagicMock()
    provider.name = name
    provider.supports_symbol.return_value = True
    return provider


def test_composite_reads_bars_from_one_source_and_marks_a_failed_read():
    mock_alpaca = _mock_provider("alpaca")
    mock_alpaca.fetch_bars.side_effect = TimeoutError("Alpaca rate limited")
    mock_yf = _mock_provider("yfinance")
    mock_yf.fetch_bars.return_value = _frame()

    composite = CompositeMarketDataProvider(
        providers=[mock_alpaca, mock_yf],
        retry_policy=RetryPolicy(max_retries=1, backoff_factor=0.01),
    )

    result = composite.fetch_bars("SPY", "1d")
    assert result.empty and result.attrs[BARS_UNAVAILABLE_ATTR] is True
    assert mock_alpaca.fetch_bars.call_count == 2  # 1 initial + 1 retry
    mock_yf.fetch_bars.assert_not_called()


def test_a_bar_read_past_its_deadline_is_marked_unavailable():
    primary_calls = 0

    def slow_bars(*args, **kwargs):
        nonlocal primary_calls
        primary_calls += 1
        time.sleep(0.3)
        return _frame()

    mock_alpaca = _mock_provider("alpaca")
    mock_alpaca.fetch_bars.side_effect = slow_bars
    mock_yf = _mock_provider("yfinance")
    mock_yf.fetch_bars.return_value = _frame()

    composite = CompositeMarketDataProvider(
        providers=[mock_alpaca, mock_yf],
        retry_policy=RetryPolicy(max_retries=2, timeout_seconds=10.0),
        bar_retry_policy=RetryPolicy(max_retries=2, timeout_seconds=0.05),
    )

    result = composite.fetch_bars("SPY", "1d")
    assert result.attrs[BARS_UNAVAILABLE_ATTR] is True
    assert primary_calls == 1  # a deadline is never replayed
    mock_yf.fetch_bars.assert_not_called()


def test_bars_use_the_bar_policy_and_prices_keep_theirs():
    # Both primary reads outlast the price deadline (0.3 s) and fit inside the bar deadline (5 s):
    # bars wait for the primary, while a price that overran falls back to the next provider.
    def slow_bars(*args, **kwargs):
        time.sleep(0.8)
        return _frame()

    def slow_price(*args, **kwargs):
        time.sleep(0.8)
        return 99.0

    mock_alpaca = _mock_provider("alpaca")
    mock_alpaca.fetch_bars.side_effect = slow_bars
    mock_alpaca.fetch_latest_price.side_effect = slow_price
    mock_yf = _mock_provider("yfinance")
    mock_yf.fetch_latest_price.return_value = 101.0

    pool = BoundedReadExecutor(workers=4)  # dedicated: the shared pool's load never moves the margins
    try:
        composite = CompositeMarketDataProvider(
            providers=[mock_alpaca, mock_yf],
            retry_policy=RetryPolicy(max_retries=0, timeout_seconds=0.3),
            bar_retry_policy=RetryPolicy(max_retries=0, timeout_seconds=5.0),
            read_executor=pool,
        )

        bars = composite.fetch_bars("SPY", "1d")
        assert not bars.empty and not bars.attrs.get(BARS_UNAVAILABLE_ATTR)
        assert composite.fetch_latest_price("SPY") == 101.0  # the price deadline, not the bar one, applied
    finally:
        pool.shutdown()


def test_alpaca_does_not_claim_index_or_fx_symbols():
    p = AlpacaDataProvider(api_key="k", api_secret="s")
    assert [p.supports_symbol(s) for s in ("^VIX", "EURUSD=X", "ES=F", "/MES", "SPY", "BRK.B")] == [
        False,
        False,
        False,
        False,
        True,
        True,
    ]


def test_composite_routes_index_and_fx_symbols_to_yfinance_only(caplog):
    alpaca_stock_client = MagicMock()
    alpaca = AlpacaDataProvider(stock_client=alpaca_stock_client, crypto_client=MagicMock())
    mock_yf = _mock_provider("yfinance")
    mock_yf.fetch_bars.return_value = _frame()
    composite = CompositeMarketDataProvider(providers=[alpaca, mock_yf], retry_policy=RetryPolicy(max_retries=0))

    for symbol in ("^VIX", "EURUSD=X", "ES=F"):
        assert not composite.fetch_bars(symbol, "1d").empty
    assert alpaca_stock_client.get_stock_bars.call_count == 0
    assert not [r for r in caplog.records if getattr(r, "event", None) == "fallback_triggered"]


def test_alpaca_provider_passes_its_pacer_to_the_clients_it_builds():
    pacer = RequestPacer(150)
    p = AlpacaDataProvider(api_key="k", api_secret="s", pacer=pacer)
    assert p.stock_client.pacer is pacer and p.crypto_client.pacer is pacer


def test_composite_provider_routes_futures_directly_to_yfinance():
    mock_alpaca = MagicMock()
    mock_alpaca.name = "alpaca"
    mock_alpaca.supports_symbol.return_value = False

    mock_yf = MagicMock()
    mock_yf.name = "yfinance"
    mock_yf.supports_symbol.return_value = True
    mock_yf.fetch_bars.return_value = pd.DataFrame({"Close": [5800.0]})

    composite = CompositeMarketDataProvider(providers=[mock_alpaca, mock_yf])
    res = composite.fetch_bars("/MES", "1d")
    assert not res.empty
    mock_alpaca.fetch_bars.assert_not_called()
    mock_yf.fetch_bars.assert_called_once()


def test_market_data_fetcher_integration():
    mock_provider = MagicMock()
    dates = pd.date_range("2026-08-01", periods=60, freq="D")
    base_df = pd.DataFrame(
        {
            "Open": [500.0 + i for i in range(60)],
            "High": [505.0 + i for i in range(60)],
            "Low": [495.0 + i for i in range(60)],
            "Close": [502.0 + i for i in range(60)],
            "Volume": [10000 + i * 100 for i in range(60)],
        },
        index=dates,
    )
    mock_provider.fetch_bars.return_value = base_df
    mock_provider.fetch_latest_price.return_value = 561.0

    fetcher = MarketDataFetcher(provider=mock_provider)
    data = fetcher.fetch_data("SPY", "SPY")
    assert data.contract == "SPY"
    assert "EMA_20" in data.daily.columns
    assert "ATR_14" in data.daily.columns
    assert "RSI_14" in data.daily.columns
    assert fetcher.fetch_latest_price("SPY") == 561.0
