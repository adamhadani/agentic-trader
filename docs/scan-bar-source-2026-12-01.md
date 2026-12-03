# Scan bar source — December 1, 2026

**Finding.** Scan bar reads were silently replaced by yfinance bars when an Alpaca read ran past its 10 s
deadline. The cause is the pacer counting reads while Alpaca counts HTTP requests. The fix: pace per HTTP
request, give bar reads their own deadline, and read each frame from one source
([spec](superpowers/specs/2026-12-01-scan-bar-source-design.md)).

## Symptom

Since 2026-11-09, 279 Alpaca bar reads in the daemon ran past the 10 s read deadline. Each was replaced by
yfinance bars for that symbol and timeframe: 251 at 1h, 15 at 1d, 12 at 15m, 1 at 1m; about half static universe,
half dynamic. Most fell in the 10:35 and 14:35 scans, the rest in the 4-hourly journal-only swing job. The scan
journal still said `bars.feed: alpaca:sip` for the whole scan, and the fallback log line carries no symbol.

## Cause

- `MarketDataFetcher` took one `RequestPacer` token per provider read, at 150 per minute.
- A 1h read over 60 days returns 2–5 pages (about 170–320 hourly SIP bars a page). On 2026-11-30, pages per 1h
  read 1/2/3/4/5 occurred 63/359/104/96/1 times.
- Page receipts show 199–246 successful HTTP requests per minute in every scan and swing-job minute, against a
  limit of 200 per minute (`X-Ratelimit-Limit`; the trading API has its own 1000).
- A 429 makes alpaca-py sleep inside the read: 3 attempts, 3 s waits, codes [429, 504]. About 15–20% of scan reads
  were limited at least once. `market_data.timeout_seconds` (10 s) was both the socket timeout and the read
  deadline, so three waits plus four attempts overran it and the composite cascaded to yfinance.
- 204 of the 279 late reads finished in 10–11 s; all but two within 27 s (the two coincide with host sleep).

## Ruled out

- Bursts: a read-only replay of 150 single-page requests per minute at about 40 requests per second drew no 429.
  The total count is the cause, not the shape.
- PEAD and other catalog reads do not overlap the native fetch phase.

## Impact

No sent card (0 of 32) and no journaled candidate (0 of 129) since 2026-11-09 had a read that timed out.

**Correction (2026-12-02).** This section first said the affected names failed the coverage gate and were lost
from the scan. They were not: every suggestion scan from 2026-11-02 to 2026-12-01 journals `coverage_excluded` 0 and
`insufficient` 0 with all 177 names scanned, so a name with a timed-out read was scanned on unrecorded yfinance
bars. Replaying the TREND_PULLBACK rule on the retained Alpaca pages of those 40 scans
([thin days](native-supply-thin-days-2026-12-02.md)) gives the same 118 setups, name for name, as the scans' `Found
setup` log lines. One of those setups had a timed-out read: PRGO on 2026-11-25 PM (a 10.2 s hourly read). The scan
found it on the yfinance frame too, and `concurrent_positions` then refused it. So in this window the fallback
changed no setup and no card; its cost was the journal recording `alpaca:sip` for frames that came from yfinance.

## The fix

- **Per-HTTP pacing.** `BoundedTransport(pacer=...)` acquires the pacer before every GET attempt (pages, SDK
  429/504 retries, the connection-reset retry); mutations are never paced. `RequestPacer` grants are now evenly
  spaced, first come first served, 60 / `max_per_minute` s apart (0.4 s at 150), with no burst credit after idle:
  a sliding window would grant 150 at once and then block about 56 s inside the read deadline. News, corporate
  actions and research runners using `RequestPacer` get the same spacing.
- **Deadline.** `market_data.bar_read_deadline_seconds` (30, at most 120, at least `timeout_seconds`) bounds one
  read attempt (pacing, pages and the SDK's waits); a non-deadline failure replays up to `max_retries`, each with a
  fresh deadline. `max_requests_per_minute` (150) is documented as Alpaca data HTTP requests
  per minute. The unread `market_data.fallback_providers` YAML key was removed from `config/config.yaml`; the
  `MarketDataConfig.fallback_providers` field remains, but nothing reads it.
- **One source per bar read.** The composite reads from the first provider that supports the symbol. A failed read
  returns an empty frame with `attrs["bars_unavailable"]` and logs `market_data_all_failed`. `^`, `=` and
  `/` symbols are yfinance-only. `fetch_latest_price` keeps its fallback.
- **Classification.** A contract with an unavailable daily or hourly frame counts `funnel.fetch_failed` and logs
  `scan_bars_unavailable` (`contract`). A static contract counts once, as `funnel.fetch_failed` (never also as a
  coverage exclusion); a dynamic name is excluded with the reason `fetch_failed` (not `coverage` or
  `insufficient_bars`) and the same log, counting in `funnel.dynamic_excluded`.
- **Evidence.** Every candidate records `bars_feed` (`1d`, `1h`, `15m`; null when no feed is recorded). Each
  rate-limited GET logs `alpaca_get_rate_limited` with the URL path and, since 2026-12-02, the HTTP status the SDK
  is retrying (429 or 504).

## Side effects

- An evidence-capacity refusal (holistic review C17) is now a visible `fetch_failed`, not a yfinance frame.
- The dynamic-correlation check (off by default) fails open slightly more often, since a failed read yields None.
- Price reads (`fetch_latest_price`) are paced too, which is new since b482ccc: during scan minutes each price
  GET waits up to about 3-4 s. A worst case (a failed latest-trade read, the latest-bar read and one 429) is
  about 11 s, past the 10 s price deadline, so that read falls back to yfinance; rare once 429s are about 0.
- Deploy note: the config validator rejects `timeout_seconds` above 30 with no explicit
  `bar_read_deadline_seconds` (the shipped config is fine).
- The scan's fetch phase takes about 6 minutes instead of about 4 (about 880 requests at 150 per minute).

## Acceptance after deploy (first 10:35 scan)

- No `fallback_triggered` for bars; `alpaca_get_rate_limited` about 0.
- Page receipts at or below about 160 per minute in scan minutes; no cluster of 3 s read durations.
- `funnel.fetch_failed` about 0 (read together with the dynamic block's `fetch_failed` reasons), and every
  candidate's `bars_feed` `1d` and `1h` is `alpaca:sip` (`15m` is null when 15m bars are not fetched).

## Deferred

No process-wide Alpaca budget: PEAD, insider watch and news run outside the scan's fetch phase, and only news,
corporate actions and research have their own pacers (the PEAD provider has none). Revisit if the rate-limit log
shows other paths.
