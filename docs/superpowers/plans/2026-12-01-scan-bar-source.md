# Scan Bar Source Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Scan bars come only from the source they are recorded under, are paced per HTTP request against Alpaca's
200 per minute data limit, and are recorded per candidate.

**Architecture:**
- The bounded Alpaca transport takes an optional pacer and acquires it before every GET attempt. It also logs the
  SDK's rate-limit retries.
- The composite provider reads bars from one source, under its own whole-read deadline, and marks a failed read.
- The scan counts a failed read as `fetch_failed` and journals each candidate's frame feeds.

**Tech Stack:** Python 3.14, alpaca-py, pandas, pydantic, pytest, uv.

**Spec:** `docs/superpowers/specs/2026-12-01-scan-bar-source-design.md`

## Global Constraints

- **Mutations.** POST/PATCH/DELETE are never automatically retried. Pacing and rate-limit logging apply to GET only.
- **Schema.** No migration; the head stays `008_alpha_pipeline`.
- **No other behaviour changes.** Ranking, card selection, risk rules, gates, admission and Telegram text are
  unchanged.
- **Log content.**
  - The rate-limit log names the URL path only, never a query string, header or credential.
  - Structured log fields use allowlisted keys only (`event`, `contract`). A symbol or timeframe goes in the message
    text.
- **Pinned values (verbatim):**
  - log event `alpaca_get_rate_limited`;
  - `BARS_UNAVAILABLE_ATTR = "bars_unavailable"`;
  - config `market_data.bar_read_deadline_seconds`: default `30.0`, `gt=0`, `le=120`, and at least `timeout_seconds`;
  - `market_data.max_requests_per_minute` stays `150`, now counting HTTP requests;
  - `market_data.timeout_seconds` stays the per-request socket timeout and the `fetch_latest_price` deadline;
  - journal candidate key `bars_feed`, with exactly the keys `"1d"`, `"1h"`, `"15m"`.
- **Tests.**
  - Tests use explicit fixture config, stripped credentials and no network.
  - Run the affected test files, then `uv run pytest`, then `uv run pre-commit run --all-files`.
- **Public repo.** No local absolute paths in committed docs or configs.
- **Commits.** Implementers stage their files and report; the controller commits.

## Review Focus

1. **A 429 after the SDK's last retry** (it raises `APIError`, not `RetryException`) takes one token per attempt.
   The log counts each `RetryException` once and never logs the final `APIError` as `alpaca_get_rate_limited`.
   Task 1, `test_sdk_rate_limit_retries_are_each_paced_and_logged`.
2. **The transport-level connection retry is a second HTTP attempt** and takes a second token. Task 1,
   `test_a_connection_retry_takes_a_second_token`.
3. **`^VIX`, `EURUSD=X` and `ES=F` through the composite** reach yfinance as their only source. Alpaca is never
   called and nothing is logged as a fallback. Task 2,
   `test_composite_routes_index_and_fx_symbols_to_yfinance_only`.
4. **A primary that exceeds the bar deadline** (`ReadDeadlineExceeded`) is neither replayed nor replaced. The frame
   comes back marked unavailable. Task 2, `test_a_bar_read_past_its_deadline_is_marked_unavailable`.
5. **Test and dry-run fetchers whose frames carry no attrs** keep today's classification: not `fetch_failed`, and
   `bars_feed` all null. Only the explicit marker counts as unavailable. Task 3,
   `test_frames_without_a_marker_keep_their_classification`.

---

### Task 1: Pace and log Alpaca GETs in the bounded transport

**Files:**
- Modify: `agentic_trader/transport/alpaca.py` (`BoundedTransport.__init__`, `_one_request`)
- Test: `tests/transport/test_alpaca_transport.py`

**Interfaces:**
- Produces:
  - `BoundedTransport.__init__(self, *args, request_timeout: float, pacer: RequestPacer | None = None, **kwargs)`.
    It stores the pacer as the public attribute `self.pacer`, typed as an object with `acquire() -> None`. Import
    `RequestPacer` only under `TYPE_CHECKING` if that avoids an import cycle.
  - Every subclass (`BoundedStockDataClient`, `BoundedCryptoDataClient` and the rest) accepts `pacer=` through that
    `__init__`.

- [ ] **Step 1: Write the failing tests**

Build a `BoundedStockDataClient(FAKE_KEY, FAKE_SECRET, url_override=FAKE_BASE_URL, request_timeout=1.0, pacer=pacer)`
with a `CountingPacer`, an `acquire()` that counts calls. Monkeypatch
`agentic_trader.transport.alpaca.StockHistoricalDataClient._one_request`, as the existing tests patch
`TradingClient._one_request`.

```python
def test_a_paced_get_takes_one_token_per_http_attempt(monkeypatch):
    # parent returns {"ok": True}
    assert client._one_request("GET", f"{FAKE_BASE_URL}/v2/stocks/bars", {}, 3) == {"ok": True}
    assert pacer.calls == 1

def test_a_connection_retry_takes_a_second_token(monkeypatch):
    # parent raises requests.exceptions.ConnectionError once, then returns {"ok": True}
    assert pacer.calls == 2

def test_a_mutation_never_takes_a_token(monkeypatch):
    client._one_request("POST", f"{FAKE_BASE_URL}/v2/x", {}, 3)   # parent returns {"ok": True}
    assert pacer.calls == 0

def test_sdk_rate_limit_retries_are_each_paced_and_logged(monkeypatch, caplog):
    # parent raises alpaca.common.exceptions.RetryException twice, then returns {"bars": {}, "next_page_token": None};
    # monkeypatch alpaca.common.rest.time.sleep to a no-op; drive it through client.get("/stocks/bars", {"symbols": "SPY"})
    assert pacer.calls == 3
    limited = [r for r in caplog.records if getattr(r, "event", None) == "alpaca_get_rate_limited"]
    assert len(limited) == 2
    assert all("/v2/stocks/bars" in r.getMessage() and "?" not in r.getMessage() and "SPY" not in r.getMessage() for r in limited)

def test_a_429_after_the_last_retry_is_not_logged_as_rate_limited(monkeypatch, caplog):
    # parent raises APIError (what the SDK raises at retry == 0) → propagates unchanged
    assert pacer.calls == 1
    assert not [r for r in caplog.records if getattr(r, "event", None) == "alpaca_get_rate_limited"]

def test_an_unpaced_client_still_works(monkeypatch):
    # pacer=None: GET returns the parent result and nothing is acquired; existing TradingClient tests stay green
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/transport/test_alpaca_transport.py -v`
Expected: the new tests FAIL with an unexpected keyword `pacer`, a count mismatch, or a missing event.

- [ ] **Step 3: Implement `pacer` and the rate-limit log in `BoundedTransport`**

- For a GET with a pacer, call `self.pacer.acquire()` immediately before each `super()._one_request(...)` call: the
  first attempt and the connection-reset retry.
- Wrap each parent call so that `alpaca.common.exceptions.RetryException` is logged once at WARNING, then re-raised
  unchanged. Use `extra={"event": "alpaca_get_rate_limited"}` and a message naming `urlsplit(url).path`, for
  example `"Alpaca GET %s rate-limited (HTTP 429/504); the SDK waits and retries"`.
- Leave non-GET behaviour as is.
- Update the class docstring: GETs are paced per HTTP attempt when a pacer is given.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/transport/test_alpaca_transport.py -v`
Expected: PASS, the existing tests included.

- [ ] **Step 5: Stage**

```bash
git add agentic_trader/transport/alpaca.py tests/transport/test_alpaca_transport.py
```

### Task 2: One source per bar read, paced per HTTP request, with its own deadline

**Files:**
- Modify:
  - `agentic_trader/data/providers.py` (`AlpacaDataProvider.__init__`, `supports_symbol`,
    `CompositeMarketDataProvider`, new `BARS_UNAVAILABLE_ATTR`);
  - `agentic_trader/config.py` (`MarketDataConfig`);
  - `agentic_trader/data/market_data.py` (`MarketDataFetcher.__init__`, `fetch_data`, docstrings);
  - `config/config.yaml` (`market_data:` block).
- Test:
  - `tests/data/test_market_data_providers.py`;
  - `tests/data/test_pacing.py`;
  - the existing `MarketDataConfig` test module under `tests/config/`. Find it with `grep -rl MarketDataConfig
    tests/config`; if there is none, create `tests/config/test_market_data_config.py`.

**Interfaces:**
- Consumes: Task 1's `pacer=` keyword on `BoundedStockDataClient` and `BoundedCryptoDataClient`, and the
  `self.pacer` attribute.
- Produces:
  - `BARS_UNAVAILABLE_ATTR = "bars_unavailable"` in `agentic_trader.data.providers`;
  - `AlpacaDataProvider(..., pacer: RequestPacer | None = None)`;
  - `CompositeMarketDataProvider(providers, retry_policy=None, read_executor=None, bar_retry_policy: RetryPolicy |
    None = None)`, with attribute `bar_retry_policy` that defaults to `retry_policy`;
  - `MarketDataConfig.bar_read_deadline_seconds: float`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/data/test_market_data_providers.py
def test_composite_reads_bars_from_one_source_and_marks_a_failed_read():
    # replaces test_composite_provider_falls_back_when_alpaca_fails: same mocks, RetryPolicy(max_retries=1, backoff_factor=0.01)
    result = composite.fetch_bars("SPY", "1d")
    assert result.empty and result.attrs[BARS_UNAVAILABLE_ATTR] is True
    assert mock_alpaca.fetch_bars.call_count == 2
    mock_yf.fetch_bars.assert_not_called()


def test_a_bar_read_past_its_deadline_is_marked_unavailable():
    # primary sleeps 0.3 s; bar_retry_policy=RetryPolicy(max_retries=2, timeout_seconds=0.05); a yfinance mock is present
    assert result.attrs[BARS_UNAVAILABLE_ATTR] is True
    assert primary_calls == 1  # a deadline is never replayed
    mock_yf.fetch_bars.assert_not_called()


def test_bars_use_the_bar_policy_and_prices_keep_theirs():
    # retry_policy timeout 0.05, bar_retry_policy timeout 1.0; primary fetch_bars sleeps 0.2 s, then returns a frame
    assert not composite.fetch_bars("SPY", "1d").empty
    # primary fetch_latest_price raises; the yfinance mock returns 101.0
    assert composite.fetch_latest_price("SPY") == 101.0  # latest price still falls back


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
    # a real AlpacaDataProvider with injected MagicMock stock and crypto clients, plus a yfinance mock returning a frame
    for symbol in ("^VIX", "EURUSD=X", "ES=F"):
        assert not composite.fetch_bars(symbol, "1d").empty
    assert alpaca_stock_client.get_stock_bars.call_count == 0
    assert not [r for r in caplog.records if getattr(r, "event", None) == "fallback_triggered"]


def test_alpaca_provider_passes_its_pacer_to_the_clients_it_builds():
    pacer = RequestPacer(150)
    p = AlpacaDataProvider(api_key="k", api_secret="s", pacer=pacer)
    assert p.stock_client.pacer is pacer and p.crypto_client.pacer is pacer


# tests/data/test_pacing.py
def test_fetch_data_does_not_pace_per_read():
    # replaces test_fetch_data_acquires_the_pacer_once_per_provider_read: FakeProvider, RecordingPacer
    fetcher.fetch_data("SPY", "SPY")
    assert pacer.calls == 0


def test_the_fetcher_paces_alpaca_http_requests_and_sets_the_bar_deadline(app_config):
    # explicit fixture config with fake Alpaca keys, as other fetcher tests build one; COPILOT_TEST_ROOT is set by conftest
    fetcher = MarketDataFetcher(config=app_config, pacer=pacer)
    alpaca = fetcher.provider.providers[0]
    assert alpaca.stock_client.pacer is pacer
    assert fetcher.provider.bar_retry_policy.timeout_seconds == app_config.market_data.bar_read_deadline_seconds
    assert fetcher.provider.retry_policy.timeout_seconds == app_config.market_data.timeout_seconds


# config tests
def test_bar_read_deadline_defaults_to_30_and_must_cover_the_socket_timeout():
    assert MarketDataConfig().bar_read_deadline_seconds == 30.0
    with pytest.raises(ValidationError):
        MarketDataConfig(timeout_seconds=10.0, bar_read_deadline_seconds=5.0)
    with pytest.raises(ValidationError):
        MarketDataConfig(bar_read_deadline_seconds=121.0)
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/data/test_market_data_providers.py tests/data/test_pacing.py tests/config -v`
Expected: the new tests FAIL (missing names or attributes, a fallback still taken, or per-read pacing still present).

- [ ] **Step 3: Implement**

- **`AlpacaDataProvider.__init__`**: add `pacer`, and pass `pacer=pacer` to the bounded clients it builds. Injected
  clients are used as given.
- **`supports_symbol`**: return False when the symbol starts with `/` or `^`, or contains `=`.
- **Composite `fetch_bars`**:
  - Build `RunnableWithFallbacks` with `fallbacks=[]` and `retry_policy=self.bar_retry_policy`.
  - On `AllFallbacksExhaustedError`, log `market_data_all_failed` as today; symbol and timeframe are already in the
    message.
  - Return `pd.DataFrame()` with `attrs[BARS_UNAVAILABLE_ATTR] = True`.
  - Update the class docstring: bars come from one source, latest prices still cascade.
- **`MarketDataConfig`**: add the field with the pinned bounds and a `model_validator(mode="after")` requiring at
  least `timeout_seconds`. Re-describe `max_requests_per_minute` in its comment or docstring as Alpaca data HTTP
  requests per minute for the scan fetcher (pages and retries count).
- **`MarketDataFetcher.__init__`**: pass `pacer=self.pacer` to `AlpacaDataProvider`, and pass
  `bar_retry_policy=dataclasses.replace(retry_policy, timeout_seconds=md_cfg.bar_read_deadline_seconds)` to the
  composite. With no `md_cfg`, use the field default.
- **`fetch_data`**: remove the three `self.pacer.acquire()` calls. Update the comment that says the composite
  "never falls back to yfinance on an entitlement refusal": bars never fall back at all now.
- **`config/config.yaml`**: under `market_data:`, set `bar_read_deadline_seconds: 30.0` with a one-line comment
  (whole bar-read deadline: covers pacing and alpaca-py's 3 s rate-limit waits; `timeout_seconds` stays per
  request). Change the `max_requests_per_minute: 150` comment to "Alpaca data HTTP requests per minute (pages and
  retries count; Alpaca allows 200)". Remove `fallback_providers: - "yfinance"` from `market_data:` only if no code
  reads `MarketDataConfig.fallback_providers` (check with grep). Otherwise leave it, and note the dead key in the
  report.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/data tests/config tests/resilience -v`, then `uv run pytest`.
Expected: PASS. Fix any test that asserted the old bar fallback or per-read pacing by asserting the new behaviour;
list each one in the report.

- [ ] **Step 5: Stage**

```bash
git add agentic_trader/data/providers.py agentic_trader/config.py agentic_trader/data/market_data.py config/config.yaml tests/data tests/config
```

### Task 3: Scan classifies unavailable bars and journals each candidate's feeds

**Files:**
- Modify: `agentic_trader/agent/copilot.py`. Touch three places in `run_scan`:
  - next to `funnel = ScanFunnel()` (around line 1227);
  - the per-contract loop (around lines 1408–1440);
  - both `_journal_scan_ranking(` calls (around lines 2119 and 2301), plus that method's signature and its candidate
    dict (around lines 2612–2700).
- Test: `tests/agent/test_scan_journal_funnel.py`

**Interfaces:**
- Consumes: Task 2's `BARS_UNAVAILABLE_ATTR` from `agentic_trader.data.providers`. A failed read's frame is empty,
  with that attr True; a successful frame carries `attrs["feed"]`, for example `"alpaca:sip"` or `"yfinance"`.
- Produces: the `_journal_scan_ranking(..., bar_feeds: Mapping[str, Mapping[str, str | None]], ...)` keyword, and
  the `bars_feed` key on every journaled candidate.

- [ ] **Step 1: Write the failing tests**

Use the module's existing desks (`budget_desk` / `dynamic_desk`) and their data-fetcher doubles. Set frame attrs
on the fetched `ContractMarketData` frames, for example by wrapping the desk's `data_fetcher.fetch_data`.

```python
async def test_a_contract_whose_hourly_bars_are_unavailable_counts_fetch_failed(...):
    # one contract's hourly frame: pd.DataFrame() with attrs[BARS_UNAVAILABLE_ATTR] = True
    funnel = (await ranked_events(temp_db))[0]["payload"]["funnel"]
    assert funnel["fetch_failed"] == 1 and funnel["insufficient"] == 0
    assert that contract is not among the payload's candidates

async def test_every_journaled_candidate_records_its_bar_feeds(...):
    # frames tagged attrs["feed"] = "alpaca:sip" for daily and hourly; the 15m frame left empty with no attrs
    for c in payload["candidates"]:
        assert c["bars_feed"] == {"1d": "alpaca:sip", "1h": "alpaca:sip", "15m": None}

async def test_frames_without_a_marker_keep_their_classification(...):
    # the desk's untouched doubles (no attrs at all): the funnel matches today's values and every bars_feed is all-None
    assert all(c["bars_feed"] == {"1d": None, "1h": None, "15m": None} for c in payload["candidates"])
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/agent/test_scan_journal_funnel.py -v`
Expected: the new tests FAIL (`insufficient` counted instead, or a `KeyError: 'bars_feed'`).

- [ ] **Step 3: Implement**

- **The `bar_feeds` map.** Create a local `bar_feeds: dict[str, dict[str, str | None]] = {}` beside `funnel`. In
  the per-contract loop, right after the fetch-exception check, record
  `{"1d": data.daily.attrs.get("feed"), "1h": data.hourly.attrs.get("feed"), "15m": data.fifteen_minute.attrs.get("feed")}`.
- **Failed reads.**
  - Where `data.daily.empty or data.four_hour.empty` is checked today, first check whether `data.daily` or
    `data.hourly` carries `attrs.get(BARS_UNAVAILABLE_ATTR)`. Check the hourly frame rather than the 4h one: the
    4h resample of an empty frame drops attrs.
  - If either does: `funnel.fetch_failed += 1`, append to `summary["fetch_failed"]`, log a WARNING
    `"Bars unavailable for %s; counted as fetch_failed"` with `extra={"event": "scan_bars_unavailable", "contract":
    contract}`, then `continue`.
  - Keep the `alpha_shadow.observe` call where it is, before this check.
- **Journal.** Pass `bar_feeds=bar_feeds` to both `_journal_scan_ranking` calls, and add the keyword to its
  signature. In the candidate dict, add
  `"bars_feed": dict(bar_feeds.get(candidate.contract) or {"1d": None, "1h": None, "15m": None})` beside `news`,
  with a one-line comment: the observed source of each bar frame, beside the scan-level configured `bars`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest tests/agent -v`, then `uv run pytest`.
Expected: PASS.

- [ ] **Step 5: Stage**

```bash
git add agentic_trader/agent/copilot.py tests/agent/test_scan_journal_funnel.py
```

### Task 4: Docs: diagnosis, contracts and readers

**Files:**
- Create: `docs/scan-bar-source-2026-12-01.md`
- Modify: `docs/production.md`, `docs/card-evidence.md`, `docs/native-supply-2026-11-07.md`, `CLAUDE.md`
  (contract 8, the scan-bars paragraph around line 180)

**Interfaces:**
- Consumes: the spec's Diagnosis and Acceptance sections, and the names from Tasks 1–3.

- [ ] **Step 1: Write `docs/scan-bar-source-2026-12-01.md`**

It records the diagnosis and the post-deploy acceptance checks from the spec, numbers verbatim:
- 279 reads;
- pages per 1h read 1/2/3/4/5 = 63/359/104/96/1;
- 199–246 HTTP requests per minute against a limit of 200;
- the SDK constants 3 / 3 s / [429, 504];
- 204 of 279 late reads finished in 10–11 s;
- the replay ruled bursts out;
- 0 of 32 signals and 0 of 129 candidates affected, with about 8 expected by chance.

It also records:
- **The fix**: per-HTTP pacing, `bar_read_deadline_seconds`, one source per bar read, the `fetch_failed`
  classification, `bars_feed` and `alpaca_get_rate_limited`.
- **A side effect**: an evidence-capacity refusal (holistic review C17) is now a visible `fetch_failed`, not a
  yfinance frame.
- **Deferred**: other consumers keep their own per-read pacers.

No local absolute paths.

- [ ] **Step 2: Update the readers**

- **`docs/card-evidence.md`**: the candidate's `bars_feed` field, null when the frame has no recorded feed. The
  funnel's `fetch_failed` now includes reads that failed inside `fetch_data`.
- **`docs/production.md`**: the market-data or scan section gets per-HTTP pacing at
  `market_data.max_requests_per_minute`, `bar_read_deadline_seconds`, "scan bars never fall back to yfinance", and
  how to read `alpaca_get_rate_limited` and `scan_bars_unavailable`.
- **`docs/native-supply-2026-11-07.md`**: a one-line pointer to the new doc.
- **`CLAUDE.md` contract 8**: replace "so no SIP request is recent enough to 403 into a silent yfinance fallback"
  with wording to this effect:
  - no SIP request is recent enough to 403;
  - a bar read uses exactly one source (a failed Alpaca read is `fetch_failed`, never a yfinance frame) and is paced
    per HTTP request at `market_data.max_requests_per_minute`;
  - every `scan_candidates_ranked` candidate records `bars_feed`.
  Keep the rest of the paragraph intact.

- [ ] **Step 3: Verify**

Run: `uv run pre-commit run --all-files`
Expected: PASS.

- [ ] **Step 4: Stage**

```bash
git add docs/scan-bar-source-2026-12-01.md docs/production.md docs/card-evidence.md docs/native-supply-2026-11-07.md CLAUDE.md
```
