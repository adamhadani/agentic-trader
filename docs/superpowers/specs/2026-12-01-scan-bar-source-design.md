# Scan bars: one source per read, paced per HTTP request (design)

Operator request (ops review 2026-11-25, approved 2026-12-01 "go ahead", standing design trust): scan bars must
never be ranked on unrecorded yfinance bars; record the actual bar source per candidate; find out why Alpaca
reads exceed 10 s.

## Diagnosis (evidence, 2026-12-01)

- **Symptom.** Since 2026-11-09, 279 Alpaca bar reads in the daemon ran past the 10 s read deadline. Each was
  silently replaced by yfinance bars for that symbol and timeframe:
  - by timeframe: 251 at 1h, 15 at 1d, 12 at 15m, 1 at 1m;
  - by name: about half static universe, half dynamic.
  - Most fell in the 10:35 and 14:35 scans, the rest in the 4-hourly journal-only swing job. The scan journal still
    said `bars.feed: alpaca:sip` for the whole scan.
  - The fallback log line carries no symbol: `RuntimeLogFormatter` serializes only allowlisted keys.
- **Cause: the pacer counts reads, but Alpaca counts HTTP requests.**
  - `MarketDataFetcher` takes one `RequestPacer` token per provider read, at 150 per minute.
  - A 1h read over 60 days comes back in 2–5 pages: Alpaca returns about 170–320 hourly SIP bars per page even with
    `limit=10000`. On 11-30, 1h acquisitions had 1 page 63 times, 2 pages 359 times, 3 pages 104 times, 4 pages 96
    times and 5 pages once.
  - The page receipts show 199–246 successful HTTP requests per minute in every scan minute and swing-job minute.
    `X-Ratelimit-Limit` is 200 per minute for the data API; the trading API has its own limit of 1000.
- **Mechanism.**
  - A 429 makes alpaca-py sleep inside the read (`DEFAULT_RETRY_WAIT_SECONDS` 3, `DEFAULT_RETRY_ATTEMPTS` 3, codes
    [429, 504]).
  - Read durations cluster at 0, 3, 6–7 and 10+ s. About 15–20% of scan reads were rate-limited at least once.
  - `market_data.timeout_seconds` (10 s) is both the per-request socket timeout and the whole-read deadline. Three
    waits plus four attempts exceed it, the composite discards the read, and it cascades to yfinance.
  - 204 of the 279 late reads completed at 10–11 s. All but two finished within 27 s; the two outliers coincide with
    host sleep.
- **Ruled out.**
  - A read-only replay of the burst shape, 150 single-page requests per minute at about 40 requests per second, got
    no 429. The burst shape is not the cause; the total count is.
  - PEAD and other catalog reads do not overlap the native fetch phase.
- **Impact so far.**
  - No sent card (0 of 32 signals since 11-09) and no journaled candidate (0 of 129) had a timed-out read in its
    scan. Chance alone would predict about 8.
  - This is consistent with yfinance frames failing the coverage gate: those names were quietly lost from the scan
    rather than mis-carded. That is a supply loss of about 3–15 names per scan.

## Goals

1. **One source per bar read.** A bar frame comes from the first provider that supports the symbol, or the read
   fails. It never silently changes source.
2. **Pace what Alpaca counts.** The scan fetcher's pacer takes one token per HTTP request to Alpaca's data API,
   every page and every SDK retry included, at `market_data.max_requests_per_minute` (150).
3. **Reads that succeed are kept.** The whole-read deadline for bars covers the pacer's waits and the SDK's
   rate-limit waits.
4. **Evidence.** Every journaled candidate records the source of each of its bar frames. A failed read counts as
   `fetch_failed`. Each rate-limited GET is logged.

## Non-goals

- `fetch_latest_price` keeps its fallback and its 10 s deadline (position monitor, paper broker).
- No process-wide shared Alpaca budget across consumers. PEAD, insider watch, news, card stats and research keep
  their own pacers, which run outside the scan's fetch phase. Revisit only if the new rate-limit log shows other
  paths.
- No change to ranking, card selection, risk, gates, admission, `cards outcomes` readers, Telegram text or schema
  (head stays 008).

## Anti-goals

- **Fewer names scanned than today.** Acceptance: `fetch_failed` is about 0 per scan after deploy.
- **Any retry of POST/PATCH/DELETE.** Pacing and logging touch GETs only, and mutations still never retry.

## Approaches considered

- **A. Fail closed only** (drop the yfinance cascade). Every residual timeout becomes a dropped name, so this one
  alone loses supply.
- **B. Even spacing of the existing pacer.** Rejected as a cure for the 429s: the replay shows bursts are not the
  cause. Adopted later for a different reason (see Design item 5).
- **C. Lower the per-read rate** (about 110 per minute). This is a config-only change, but page counts vary by
  name and time of day, so the margin is a guess.
- **D. Shared process-wide data pacer in the transport.** It covers every consumer. It is wider than the evidence
  needs, and it puts every caller's pacing waits inside its deadline. Deferred.
- **E (chosen). Combine the parts.**
  - The scan fetcher's pacer moves from per read to per HTTP request: the bounded data clients acquire it per GET
    attempt.
  - Bar reads get their own whole-read deadline.
  - The composite reads bars from one source.
  - The scan classifies failed reads and journals the per-candidate source.
  - The transport logs rate-limited GETs.

## Design

1. **Transport** (`transport/alpaca.py`).
   - `BoundedTransport.__init__` takes an optional `pacer` (anything with `acquire()`).
   - A GET acquires one token immediately before each HTTP attempt in `_one_request`: the first attempt, the one
     transport-level connection retry, and every page and SDK retry, since each passes through `_one_request`.
   - Non-GET methods never acquire.
   - When the SDK's `_one_request` raises `RetryException` (429/504 with retries left), log a WARNING with event
     `alpaca_get_rate_limited`. The message names the URL path only, never a query string or header. Then re-raise
     unchanged, so the SDK's own wait and retry behave as before.
2. **Provider** (`data/providers.py`).
   - `AlpacaDataProvider(..., pacer=None)` passes `pacer` to the bounded stock and crypto clients it constructs.
     Injected clients are used as given.
   - `supports_symbol` is False for `^`-prefixed and any `=`-containing symbol (index or FX), so those route to
     yfinance as their only source.
3. **Composite** (`data/providers.py`).
   - `fetch_bars` runs only the first supporting provider, with no fallbacks, under `bar_retry_policy`. That is a
     new keyword, defaulting to `retry_policy`.
   - On failure it returns an empty frame with `attrs["bars_unavailable"] = True` (constant
     `BARS_UNAVAILABLE_ATTR`). It logs `market_data_all_failed` at ERROR as today, with symbol and timeframe in the
     message text.
   - `fetch_latest_price` is unchanged.
4. **Config.** `MarketDataConfig.bar_read_deadline_seconds: float`, default 30.0, with `gt=0` and `le=120`, and a
   validator requiring it to be at least `timeout_seconds`. It ships in `config/config.yaml` with a comment.
   `max_requests_per_minute` is re-documented as Alpaca data HTTP requests per minute for the scan fetcher.
5. **Fetcher** (`data/market_data.py`).
   - `MarketDataFetcher` passes its pacer to the `AlpacaDataProvider` it constructs, and `bar_retry_policy` (the
     retry policy with `timeout_seconds = bar_read_deadline_seconds`) to the composite.
   - `fetch_data` no longer acquires the pacer per read.
   - yfinance reads (futures, keyless ad hoc tools) are unpaced. This is my call: Alpaca's limit is what the pacer
     exists for.
   - **`RequestPacer` grants are evenly spaced**, reserved first come first served at `60 / max_per_minute` s
     apart (0.4 s at 150). The first grant after an idle spell is immediate, and idle time earns no burst credit.
     - Why (Task 2 review ruling): the pacer is now acquired inside the read deadline. A sliding window granted
       150 at once and then blocked for about 56 s, which discarded bar reads already in flight and pushed scan-time
       price reads past their 10 s deadline.
     - Spaced, a wait is bounded by the reservations ahead of it: about 3–4 s with 8 scan threads.
     - Price reads stay paced, because they count against Alpaca's 200 per minute.
6. **Scan** (`agent/copilot.py`).
   - When a contract's daily or hourly frame carries `BARS_UNAVAILABLE_ATTR`, it counts as `funnel.fetch_failed`
     (summary `fetch_failed`, label "market data unavailable") instead of `insufficient`, logged with the
     allowlisted `contract` key.
   - The shadow observation order is unchanged: an unavailable frame is still recorded as an invalid shadow
     observation.
   - Every journaled candidate gets `bars_feed: {"1d": …, "1h": …, "15m": …}` from each frame's `attrs["feed"]`
     (null when absent or not fetched). The scan-level `bars` block is unchanged.
7. **Docs.**
   - Add `docs/scan-bar-source-2026-12-01.md` (this diagnosis and the acceptance checks).
   - Update `docs/production.md`, `docs/card-evidence.md` (the candidate `bars_feed` field and the `fetch_failed`
     meaning), `docs/native-supply-2026-11-07.md` (a pointer) and the CLAUDE.md contract 8 sentence about the
     silent yfinance fallback.

## Acceptance after deploy (first 10:35 scan)

- No `fallback_triggered` for bars.
- `alpaca_get_rate_limited` is about 0.
- Page receipts stay at or below about 160 per minute in scan minutes.
- No cluster of 3 s read durations.
- `funnel.fetch_failed` is about 0.
- Every candidate's `bars_feed` is `alpaca:sip`.
- The fetch phase takes about 6 minutes instead of about 4. This is expected: about 880 HTTP requests at 150 per
  minute.

## Left to the builder

Test doubles, and the exact log wording (path and type names only).
