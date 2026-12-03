# Native card supply on thin days — December 2, 2026

**Finding.** On the days with no native card, nothing between the strategy and the card dropped a candidate. The
scan's main strategy, long TREND_PULLBACK (21 of the 22 native cards; one was a squeeze breakout), found no setup
or one. Its trigger needs a 4h RSI dip below 45 by a name that is still within 0.5 ATR of its 4h EMA20, inside a
daily uptrend. In this month that combination came mostly after a market pullback that had steadied, and rarely in
a rising tape or during a sharp down-leg, so supply swung with the market: 10–19 setups a scan on 2026-11-20 and
11-23, none on 2026-11-30 and none or one on 12-01. This document is descriptive. It changes no threshold,
strategy, budget or gate.

## Cards per session, 2026-11-02 → 12-01

- 21 sessions (Thanksgiving closed).
- 40 suggestion scans: 11-27 was a half day with one scan, and the 11-20 PM scan did not run because trading was
  halted by a lifetime review (a halted scan journals nothing).
- A native card was sent on 16 sessions. None on 11-02, 11-03, 11-05, 11-30 and 12-01.
- PEAD or insider-watch cards were sent on 11-02, 11-03 and 11-05, so every session up to 11-27 had at least one
  card. 2026-11-30 and 12-01 are the first sessions with no card of any kind.

## Where the 40 suggestion scans lost candidates

| Outcome | Scans | Detail |
| --- | ---: | --- |
| No raw setup | 9 | 11-03 AM, 11-04 PM, 11-05 AM and PM, 11-12 PM, 11-17 PM, 11-30 AM and PM, 12-01 PM |
| Setups, no card | 9 | earnings blackout, `card_policy` or the broad-index exclusion (11-02 AM and PM, 11-03 PM), correlation group (11-06 PM, 11-11 AM), class notional cap (11-16 PM), book full at 8 positions (`concurrent_positions`, 11-24 PM, 11-25 PM), filing veto (12-01 AM) |
| Card sent | 22 | one per scan, the configured `scan.max_cards_per_scan` |

All 40 scans scanned all 177 names with `coverage_excluded`, `insufficient` and `fetch_failed` at 0. Beyond the
one-card budget, 65 admitted candidates went unsent (`per-scan budget spent`), 35 of them on 11-20 and 11-23. The
budget binds only on rich days; it never costs a card on a thin one.

## Why the strategy goes quiet

**Method.** An offline replay rebuilt each scan's daily and hourly frames from the Alpaca bar evidence the scan
retained (`market-data/<date>/<capture>/page-*.json`). All 14,157 rebuilt frames match their recorded frame hash.
The replay ran the production indicator code (`MarketDataFetcher.compute_daily_indicators`, `resample_to_4h`,
`compute_intraday_indicators`) and the rule's shipped thresholds over the scan's 157 static and 20 dynamic names.
It reproduces the scans' TREND_PULLBACK setups, name for name, against their `Found setup` log lines (118 setups
across 40 scans). It reads no outcomes, so it is not a research read and needs no window-ledger row.

**Funnel among 177 names** (cumulative: uptrend, then near the EMA, then the dip; the RSI ≥ 40 recovery step never
removed a name):

| Scans | Daily uptrend | Near 4h EMA20 | And dipped | Uptrend names: median (close − EMA20) / ATR | Uptrend names: median 4h RSI | Uptrend names with a dip |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 9 with no setup | 51–70 | 0–29 | 0 | −0.68 to +1.90 | 45.8–65.4 | 2–45% |
| 23 with 1–4 | 43–67 | 7–31 | 1–4 | −0.94 to +1.69 | 43.5–63.8 | 2–58% |
| 8 with 5 or more | 44–66 | 11–36 | 5–19 | −0.65 to +0.94 | 46.2–57.2 | 14–69% |

In 8 of the 9 scans with no setup the count reaches zero at the dip step: names near the EMA had not dipped, and
names that had dipped were not near the EMA. On 11-04 PM it reaches zero one step earlier: no uptrend name was near
the EMA. The no-setup scans come in two kinds:

- **Rising or recovering tape** (11-03 AM, 11-04 PM, 11-05, 11-12 PM, 11-30, 12-01 PM). Uptrend names sit 0.4–1.9
  ATR above the EMA with RSI in the mid-50s to mid-60s, and 2–18% of them dipped.
- **Sharp down-leg** (11-17 PM). 45% of uptrend names dipped, but they had fallen more than 0.5 ATR through the EMA
  (median −0.68 ATR).

Five of the eight rich scans (11-18, 11-20 AM, 11-23) follow a selloff that had steadied: the median uptrend name
is between −0.65 and +0.19 ATR from its EMA, and 57–69% of them dipped. The other three (11-11 PM, 11-13 PM, 11-24
PM) had 5–7 setups in a firmer tape, with the median uptrend name +0.39 to +0.94 ATR above its EMA and 14–22% of
them dipped. Squeeze breakouts added at most one setup a scan and do not fill the gap.

## What would change supply

These are operator choices, not proposals for a build. The sent-card record is −0.68R on 37 matured cards (−0.32R
net of a beta-matched SPY; `cards outcomes`, 90 days to 2026-11-25), so more cards are not better cards by
themselves.

- **Accept.** The desk's main strategy rests in rising tapes, and catalog cards arrive around events.
  **Operator decision (2026-12-03): accept.** No supply change is planned.
- **A second setup for up-tapes, or a shallower dip.** Either is a strategy or gate change. It needs a
  predeclared research read on replayed history, judged net of a beta-matched SPY, with its ledger row before it
  reads.
- **Budget or universe.** The per-scan budget binds only on rich days. Thin-day setups scale roughly with the
  number of names (zero or one per 177), and the fetch phase scales with it too: about 6 minutes for 177 names at
  150 requests a minute.

## Also in this change

- `alpaca_get_rate_limited` names the HTTP status the SDK is retrying: 429 is a rate limit, 504 an Alpaca gateway
  timeout. On 2026-12-01 at 10:10–10:11 ET eight trading-API reads logged it before the status was recorded.
- The [scan bar source](scan-bar-source-2026-12-01.md) impact section is corrected: the yfinance fallback changed
  no setup in this window.
- Read durations after the 2026-12-01 deploy leave headroom under the 30 s bar deadline. Over every run that day
  (the 10:35 and 14:35 scans and the 11:24 and 15:24 swing jobs), 1h reads were p99 13.6–14.4 s and at most 14.4 s;
  1d and 15m reads were at most 4.3 s.
