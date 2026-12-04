---
layout: default
title: Production Operations — Agentic Trader
---

# Production operations

Current local baseline: **Alpaca paper**, PostgreSQL, one macOS launchd daemon and
one Telegram poller. `EXECUTION_MODE=alpaca` plus `ALPACA_PAPER=true` selects the
broker's paper account. `EXECUTION_MODE=paper` selects the local simulator.

See [development notes](development-notes.md), [CLI reference](cli-reference.md),
[incident remediation](incident-2026-09-15.md), and [architecture review](architecture-review.md).

## Ownership and scheduling

`com.agentictrader.copilot` runs `uv run copilot daemon` from this checkout after
its launchd shell sources `.envrc`. `com.agentictrader.watchdog` checks the PID and runs the external readiness monitor every
60 seconds; the weekly `com.agentictrader.alphaminer` job is retired (see below). Do not start a second daemon,
`listen`, or Compose service while the installed poller owns the bot.

- Swing scans: every four hours from startup, immediate first run, all timeframes, the whole
  `universe:`. They are **journal-only** (`ScanBudget.JOURNAL_ONLY`): they collect and rank as any
  budgeted scan does, then journal each native candidate as `scan_candidates_ranked` with
  `trigger=swing_scan`, `budget=journal_only` and outcome `journal_only`. They send no card, call no
  LLM, record no signal and spend no card budget, so the run at daemon start cannot take a session
  slot (the defect behind 61 restarts in 33 days). That run is kept, deliberately: it gives the `scan`
  readiness component an observation in each daemon run (`scan_max_age_seconds` is not
  session-aware). The suggestion scans own the cards.
  The job has no session gate of its own, but `run_scan` applies its shared `all` gate: open whenever
  futures or equities trade. When both are closed (weekends, holidays, the daily futures halt) the scan
  ends there with `Session gate checked: Primary markets closed …`. In futures-only hours it reaches
  contract selection (`_select_contracts`), which drops closed-session equities and the futures Alpaca
  cannot execute, and ends as `Idle: nothing eligible`. Either way SCAN is observed ready and nothing
  is journaled.
- Suggestion scans: cron on the New York clock, weekdays, at
  `scheduler.suggestion_scan_times_et` (see below). They also add the dynamic
  suggestion universe.
- Intraday scans: **disabled in the shipped config** (`scheduler.intraday_scan_enabled: false`): with
  Alpaca execution the explicit `contracts:` are idle by construction and each run still costs bar
  requests and the scan lock. When enabled: every 15 minutes from startup, session gated, `15m`
  filter, restricted to the contracts configured explicitly under `contracts:`
  (`AppConfig.non_universe_contracts`) — never the universe — and journal-only
  (`ScanBudget.JOURNAL_ONLY`), so it can send no card. A restricted scan journals nothing.
- Position monitor: every minute, with additional broker stream wakeups.
- Macro briefing: weekdays 12:30. Automatic legacy retuning is removed. Cron schedules
  inherit scheduler/system timezone. Intervals are not candle-close aligned.
- Alpha miner: **retired 2026-10-14** (the per-symbol ETF32 miner produced no finalist in 62
  runs). `launchd.sh install-miner` and `run-miner` print a retirement notice and install or run
  nothing; `install` loads the daemon and watchdog only; `uninstall-miner` still removes a stale
  plist (run it on the installed checkout to unload the old weekly job). Mining runs as
  predeclared pooled campaigns under operator approval
  ([pooled mining](alpha-pooled-mining.md)). The manual `alpha mine` command remains.

Scans stage suggestions; on a live or simulator account an operator approves entry orders. On the Alpaca
paper account with `execution.auto_entry: paper` (shipped) the scheduled suggestion job also enters its sent
native cards that the LLM gate approved itself, and, with `execution.auto_entry_catalog` (shipped `["pead",
"insider_watch"]`), its PEAD-probe and insider-watch cards with no LLM approval ([auto-entry
runbook](#auto-entry-paper)); a `--no-llm` daemon's native cards and every registry alpha card stay tap-only.
Configuration loads at construction. The
journal-backed alpha registry reloads atomically between scans; external config edits still require restart.

### Suggestion scans

Two APScheduler cron jobs (`suggestion_scan_0`, `suggestion_scan_1`) run
`run_scan(asset_class="equity")` at `scheduler.suggestion_scan_times_et`, default
`["10:35", "14:35"]` New York, Monday to Friday, with `coalesce`, `max_instances=1`
and a misfire grace of `scheduler.suggestion_scan_misfire_grace_seconds` (default
1800, must be positive; every other job keeps `scheduler.misfire_grace_seconds`).
Both times follow a completed hourly bar and leave a card's four-hour validity inside
the regular session. A closed equity session is logged (`suggestion_scan_skipped`)
and skipped. The last configured time publishes an end-of-session **digest** through
the durable outbox under the key `scan-digest/{et_date}`; the digest runs even when
the session was closed, so a quiet day still reports.

**Late and missed slots (September 28).** With the host in clamshell sleep, a dark
maintenance wake fired the 10:35 job 14m38s late and the former 600-second grace
dropped it: no scan, no PEAD decision, no cards, and only an APScheduler `WARNING`
line. The grace is now 30 minutes, so a late wake still runs the scan once; the
session check inside the job, the cards' freshness/expiry rules and the PEAD
lateness cap still bound what a late scan may do. The cap
(`apriori.max_drift_lateness_seconds`, default 900) is measured at the scan's PEAD
decision point — after any wait for the scan lock and the dynamic-universe read,
not when the job fires: a 10:35 scan that reaches it later journals `pead_decision`
`status: "skipped"`, `reason: "late decision: N min after 10:35 NY"`, and prepares
nothing (see [the probe](apriori-alphas.md#part-2-live-paper-probe)). Native cards
are unaffected by the PEAD cap. A run still dropped past the grace
(`EVENT_JOB_MISSED` for a `suggestion_scan_*` job) logs `suggestion_scan_missed`
(slot, scheduled run time, `late_seconds`) and queues one durable Telegram notice
through the outbox, deduplicated per slot and New York date
(`suggestion-scan-missed/{et_date}/{HH:MM}`), for example "⚠️ 10:35 NY suggestion
scan was missed (the scheduler woke 47 min late — host asleep or event loop
blocked). If the market was open, this slot produced no cards (and no PEAD
decision)." The listener never reads the market calendar, so on an exchange holiday
the notice is conditional rather than a claimed loss. A dropped last slot adds that
the end-of-session digest was not published. The listener only schedules the outbox
write on the event loop; a failure to queue logs
`suggestion_scan_missed_notice_failed` and never propagates into the scheduler.
Coverage is not complete: `coalesce` folds a sleep spanning several weekdays into a
single missed run, so it produces one notice (for the last missed date only), and a
daemon that is down across a slot produces no notice at all (its jobs reschedule
from startup) — the external monitor and `/readyz` readiness remain the signal there.

The digest reports: number of scans, instruments actually scanned, names with
insufficient data, candidates found, cards sent, runners-up with their
`setup_quality` scores (top five), fetch failures (count and up to eight symbols),
the count of names excluded by the coverage gate, and each scan's duration. When a
scan attempted the dynamic suggestion universe, it also reports "N dynamic names
scanned (M excluded)" (see below).
It aggregates **universe suggestion scans only**: a run carrying a timeframe filter
(the 15-minute intraday job) or a symbol restriction (`copilot scan --symbols`,
Telegram `/scan` of named contracts) is excluded, and a session in which only those
ran reports that no suggestion scans ran. It is assembled from in-memory per-run
statistics trimmed to the current New York date, so a mid-session daemon restart
truncates the digest — the card budget itself is unaffected because it is derived
from the signals table, not from a counter.

The gate counts **regular-session buckets only**. SPY also prints the 08:00
pre-market and 16:00 post-market buckets that most names never do; counting them put
every seven-bucket name at about 0.79–0.80 of the reference, so the result flipped
with the time of day (roughly 100 liquid names, VTI and XLI among them, excluded at
10:35 and after the close, September 22).

Every scan also skips contracts whose asset class the configured execution mode
cannot admit (`skipped_not_executable` in the scan summary). Alpaca entry admission
accepts equities only, so on the Alpaca paper desk futures are not scanned: a futures
card could never be accepted. The simulator (`EXECUTION_MODE=paper`, including dry
scans) still scans every configured class.

**Dynamic suggestion universe (WS3, September 23).** Each scheduled suggestion scan
(and only that scan: `run_scan(shadow_evidence=True)` with no symbols and no
timeframe) adds up to `universe.dynamic.max_symbols` in-play US equities to the static
universe. The swing scan, the intraday `non_universe_contracts` job, and manual or
Telegram scans (restricted or not) never do; the one exception is Telegram
`/scan SYMBOL` of an unconfigured equity, which scans that single name as a dynamic
name (see below). The design and the filter order are in
[the WS3 spec](superpowers/specs/2026-09-23-dynamic-universe-design.md); the code is
[`screeners/dynamic_universe.py`](../agentic_trader/screeners/dynamic_universe.py).

- **Sources.** Alpaca's screener: most actives by trade count, plus market movers.
  These are read-only GETs, followed by the Alpaca asset list, which is cached per
  New York date and read as raw `/v2/assets` rows (`BoundedTradingClient.list_us_equity_assets`):
  the SDK's typed `get_all_assets` rejects the whole page when one listing sits on an exchange
  its `AssetExchange` enum has not learned, which happened on 2026-10-20 when five active names
  appeared on TXSE. Both clients are bounded (`BoundedScreenerClient` and
  `BoundedTradingClient`, with a per-request socket timeout of
  `market_data.timeout_seconds`). All of it runs off the event loop under one
  60-second bound (`DYNAMIC_UNIVERSE_TIMEOUT_SECONDS`). Any failure, including missing credentials,
  is logged once as `dynamic_universe_unavailable`, and the scan continues with the
  static universe alone.
- **Filters.** A deterministic, reason-counted filter keeps:
  - plain `^[A-Z]{1,5}$` symbols not already in `contracts:`;
  - no crypto-prefixed symbols (`BTC`, `ETH`, `SOL`, `DOGE`: the static universe
    validator's rule, since the session router treats them as crypto), reason
    `crypto_prefix`;
  - active, tradable `us_equity` assets on NYSE, NASDAQ, ARCA, AMEX or BATS;
  - no warrants, rights or units, and no volatility or option-income funds (a fund
    whose name has the whole word "VIX" or "volatility", "YieldMax", "option income"
    or "covered call"), reason `instrument`;
  - no leveraged or inverse funds;
  - a price of at least `min_price`.

  At most `max_candidates` survivors are fetched.
- **Liquidity gate (relative, self-calibrating).** After the scan's normal fetch and
  the coverage gate, a dynamic name's median `Close × Volume` over its last 20
  completed, finite daily sessions must reach the threshold. The threshold is the
  `min_dollar_volume_static_percentile` (default 0.25) percentile of the same median
  for every static universe equity, computed in the same scan from the same bars.
  - Same bars means the same feed and the same completed-rows rule: the scan-bar feed,
    `market_data.bars_feed` ([scan bars on delayed SIP](#scan-bars-on-delayed-sip)). Until
    2026-11-07 that was IEX, whose volume is a few percent of consolidated volume. An
    absolute dollar floor would be miscalibrated: the first real dry run, on IEX,
    excluded SHOP, SOFI, IONQ, CRWV and RKLB at $50M.
  - `min_median_dollar_volume` is an optional absolute floor in the feed's own units.
    It defaults to 0; when set, the larger of the two applies.
  - Fewer than 20 static equities with a full window means there is no reference.
    Every dynamic name is then excluded as `no_reference` (fail closed), and
    `dynamic_liquidity_no_reference` is logged.
  - Today's partial bar never counts on either side. The window ends at the last
    session completed before the scan's New York date, the date the shadow
    cross-section uses.
  - A fetch failure, a coverage exclusion or a failed gate drops the name before
    strategy scanning, with a reason. Such a name never counts as a scan fetch
    failure or consumes the `max_symbols` cap.
- **Treatment.** Each dynamic name gets a synthetic contract for this scan only:
  equity, multiplier 1, tick 0.01, and the symbol as ticker. `config.contracts` is
  never mutated. Every existing gate applies unchanged, including dedup, earnings,
  macro, sizing, session, LLM, card budget and card freshness. Admission, the
  tap-time checks and trailing stops use the default equity policy (multiplier 1) for
  an unconfigured equity. Dynamic names run the native strategies only: the scan
  drops every registry alpha (active or paper probe) for them, whatever the alpha's
  declared eligibility. Alpha shadow observation also skips them, so alpha evidence
  keeps its declared population.
- **One correlation group.** All dynamic names share the group `dynamic` for the
  scan's `max_cards_per_group_per_session` cap. A card recorded today whose
  provenance has `dynamic: true` counts toward it, so the paper desk issues at most
  one dynamic card per session. Admission's `max_correlated_positions` still sees
  only configured groups.
- **Evidence.** A dynamic card's provenance carries `dynamic: true` and
  `dynamic_source` (`most_actives` or `movers`). So does its `scan_candidates_ranked`
  candidate; the keys are absent for static names. The shadow cross-section stays
  `universe.groups` only, so a dynamic candidate's cross-sectional features are null.
- **Audit.** Every non-dry scan that attempts dynamic selection appends one
  `dynamic_universe_built` event under stream `scan/{et_date}` (key
  `dynamic_universe_built/{scan_id}`). It is written in its own transaction under the
  scope lock and never blocks the scan. The event carries `available`, `error`, the
  sources' `raw_counts`, the per-reason filter counts, the members with source, rank,
  price and percent change, the `scanned` names and the `excluded` names with their
  reasons. It also records the liquidity `threshold`, the `feed` it is measured in,
  and the `reference` (percentile, number of static names, value, floor). The scan
  summary holds the same under `dynamic`. The end-of-session digest adds "N dynamic
  names scanned (M excluded)", counting unique names across the session's scans, plus
  how many scans found the dynamic universe unavailable. A coverage-excluded dynamic
  name is counted there, not again under "coverage excluded".
- **Rollback.** Set `universe.dynamic.enabled: false`; suggestion scans are then
  unchanged. Like any config change, this needs a restart.
- **Deploy note: trailing stops for unconfigured equities.** The trailing-stop
  monitor now trails **any** open EQUITY position that has no `contracts:` entry,
  with the default equity policy (multiplier 1, tick 0.01, the symbol as ticker).
  This covers a dynamic name, but also any older equity position whose contract was
  removed from config. Before this change such a position was skipped with "No
  instrument policy for trailing stop". Unconfigured futures, and positions with no
  asset class, are still never touched.

  Before restarting onto this revision, list the tracked open positions and check
  which ones are unconfigured:

  ```bash
  uv run copilot positions
  uv run python - <<'PY'
  import asyncio
  from agentic_trader.config import load_config
  from agentic_trader.storage.db import SignalDatabase

  async def main():
      config = load_config()
      db = SignalDatabase(db_url=config.resolved_db_url, config=config)
      for p in await db.get_active_positions():
          if p["contract"] not in config.contracts:
              print(p["id"], p["contract"], p["asset_class"], "stop", p["stop_loss"])

  asyncio.run(main())
  PY
  ```

  Every EQUITY row printed will start trailing on the next monitor cycle once its
  price clears the breakeven or trail trigger. A confirmed replacement sends the
  usual trailing-stop notice. Resolve any row that must not trail (for example, by
  closing it) before the restart.

**Earnings blackout.** The risk evaluator's deterministic gates now include an
earnings-announcement blackout for equity candidates, right after the macro lockout
check. It looks ahead from the unofficial, keyless `api.nasdaq.com` earnings
calendar (same style as the ForexFactory macro feed: short timeout, per-date cache,
logged warning on failure) and rejects a candidate whose next report lands within
`risk.earnings_blackout_days` calendar days (default 7; 0 disables the gate and the
lookup entirely). A card that clears the gate carries a one-line `Earnings:` note
(e.g. "No report within 7 days"). When the live calendar could not be verified for every
date in the window, the gate reads the [calendar capture](#earnings-calendar-capture) as
a fallback, and a card the capture vouches for reads "No report within 7 days (calendar
capture YYYY-MM-DD)". With neither source the gate follows `risk.earnings_calendar_unknown`
(code default `open`, which never blocks on unverifiable data and labels the card
"Unverified — earnings calendar unavailable"; shipped `closed`, which refuses equity
entries). A calendar page counts only with HTTP 200, `status.rCode` 200 and a `data` object, so a soft-error
page (`data: null`) leaves the date unverified and the gate falls back to the capture, never reading it as an empty
day. Held positions are not yet
warned ahead of an earnings date — that is a follow-up, not covered by this gate.

**Card freshness (September 23).** A card is an offer valid only until the close of
the regular session it was issued in, not until the operator happens to read it. A
tap (Telegram button or CLI `execute`) re-assesses the card against the current
price, session and gates instead of blindly submitting the original bracket. The
approved bracket itself is never silently changed; any change of price or size
becomes a *new* card that needs its own fresh tap. Config lives under
`execution.card_freshness`:

| Key | Default | Meaning |
| --- | ---: | --- |
| `enabled` | `true` | `false` restores the legacy tap (admission's own drift/age checks only, no re-assessment). |
| `fresh_seconds` | 1800 | Age below which a same-session tap is still `EXECUTE`. |
| `fresh_max_r` | 0.25 | `abs(r_consumed)` bound for `EXECUTE`; `r_consumed = sign × (price − entry) / |entry − stop|`. |
| `reprice_min_risk_fraction` | 0.5 | Minimum fraction of the original stop distance the current price must still have as remaining risk for `REPRICE`. |

A tap resolves to exactly one of five outcomes:

| Outcome | Behaviour |
| --- | --- |
| `EXECUTE` | Same session, within `fresh_seconds` and `fresh_max_r`. Unchanged path: `EntryExecutionService.authorize` with the original bracket. A fresh tap keeps the original limit order resting unchanged, so reward:risk at the *current* price is not evaluated here — it only governs a would-be `REPRICE` below. The freshness decision never authorizes by itself — admission still enforces drift, macro, capacity, session and deadlines on its own terms. |
| `REPRICE` | Same session, open, past the fresh bounds, price strictly between stop and target, remaining risk and reward:risk at the current price still acceptable, and every gate (halt, session, macro, regime, earnings) passes. Reward:risk is compared rounded to two decimals, the same rounding the evaluator used to approve the card, so float noise (e.g. `1.9999999999999973`) never refuses a card the scan approved at "2.0". The old signal is atomically expired and a replacement `PENDING` signal is recorded — entry at the current price rounded to the instrument's tick, same stop/target, quantity re-derived from the risk dollars of the tapped tier (else the card's size) and then capped by the per-trade caps (`sizing.max_shares_per_trade`/`max_contracts_per_trade`, `max_trade_notional_cap`, and the shared [per-trade risk budget](risk-policy.md#the-per-trade-budget) on configured cash with the regime's risk multiplier clamped to [0.10, 1.0]); a size that rounds or caps to zero is `MISSED` instead — in the *same* transaction as its outbox notification, so a crash never leaves a replacement without its card or a card without its signal. The tap reply says a re-priced card was sent; the new card needs its own tap. A versioned alpha card (`alpha_version`/`alpha_policy`) is never re-priced: its immutable execution policy owns the entry limit and bracket, so this outcome executes the original bracket instead and admission's age/drift/policy checks decide. |
| `MISSED` | Same session, but the geometry or a gate fails (through the stop/target, too close to the stop, a failing gate, or — only for a would-be re-price — current-price reward:risk below the larger of `risk.min_risk_reward_ratio` and the cached regime's threshold). The old signal is expired and the reply offers **[🔄 Re-evaluate]**. |
| `EXPIRED` | The issuing session has ended (`now ≥ valid_until`) or the session refuses entries (`entry_session_open`: closed, or outside regular hours while `session.enforce_rth` is set). The old signal is expired; the reply gives the reason and the broker's next regular open, and offers **[🔄 Re-evaluate]**. `EXPIRED` is a live signal status, not a terminal-only label: every status-gated query (duplicate rule, `/perf`, positions) already treats it as non-executed. A `next_session_close` card expires this way only once `valid_until` has passed; before that a closed-session tap is `WAITING`. |
| `WAITING` | Only for a card whose validity is `next_session_close` ([card evidence](card-evidence.md#card-validity)): the session refuses entries but `now < valid_until`. Nothing changes: the card stays `PENDING`, the tap is journaled `waiting`, the reply is "⏳ Market closed; card valid until Www DD HH:MM NY. Next regular open YYYY-MM-DD HH:MM UTC." and Telegram restores the tapped button. |

A price fetch failure, or a tap-time session/gate read failure (regime, macro,
earnings), refuses the tap with a retryable message and leaves the card `PENDING`
exactly as it was — safe to tap again. All tap-time reads share one 15-second bound
(`TAP_CHECK_TIMEOUT_SECONDS`); a timeout is the same retryable refusal. Telegram restores the original keyboard
(the tapped execute button plus dismiss) on the card so the operator can retry
without a fresh scan; a multi-tier card only gets back the tier that was actually
tapped, since the others are not reconstructable from the reply alone.

**Card validity option (October 8).** `card_policy.validity: next_session_close` keeps a native,
non-policy-locked equity card valid until the next trading day's regular close (holidays skipped,
early closes kept) instead of today's; the card shows `Valid until: Www DD HH:MM NY` (the dated form is used whenever the close falls after
the New York issue date, for example a CME evening-session futures card, not only under this option). A tap while the
market is closed then answers `WAITING` and the card stays live; the next session's tap re-prices or
misses as usual, and a scan skips a setup that already has a live card (`live card pending`). The
default `session_close` keeps every existing tap result.
A native card recorded with `execution.native_entry_lifetime: session` (alpaca mode, equity cards) that is
executed and still unfilled is cancelled by the lifetime service at its submission session's close + 5 minutes
(16:05 New York, 13:05 on an early close; the card says "Unfilled entry is cancelled at the session close"), while
the host is still awake, with `submitted_at` + 57,600 s as the outer bound; see
[native entries](alpha-trade-lifetimes.md#native-entries). A marked entry found filled after that deadline gets
one "cancel was missed" notice, without a halt. Earlier cards are not bounded. A native card cancelled unfilled
this way ends `FAILED`, so the same setup may be carded again next session. See
[card evidence](card-evidence.md#card-validity).

**Session-close card sweep (September 24).** Correctness never depended on the buttons
themselves, only on tap-time re-assessment — but an untapped card's Execute/Dismiss kept
looking live in Telegram long after its session ended. A `card_expiry_sweep` job (every 5
minutes, also at startup, regardless of halt state — expiring a card releases no risk and
adds none) calls `TradingCopilot.expire_stale_cards()`, which runs
`SignalDatabase.expire_stale_signals(now, configured_contracts=...)`. That method applies
the exact same rule as a tap (`execution/freshness.py::card_is_stale`, sharing
`card_session_over`/`valid_until_from_provenance` with `assess_card` so the two paths
cannot drift) to every `PENDING` card in scope, atomically flips each stale one to
`EXPIRED` and enqueues one `CARD_EXPIRED` outbox notification per row changed in the same
transaction. Delivery (`NotificationDispatcher` → `TelegramNotifier.strike_expired_card`)
reads the card's `telegram_message_id` at send time and edits its keyboard: a single
**[🔄 Re-evaluate]** button when the contract is still configured, or no buttons at all for
a dynamic suggestion-universe name. A card that was never delivered to Telegram, or a
Telegram edit that fails because the message is already gone, unchanged, or names an id
Telegram no longer recognizes, is acknowledged without retry; an unconfigured/unbuilt
Telegram client instead fails like every sibling sender, so the outbox retries and
eventually dead-letters rather than reporting a strike that never happened. A tap that
still lands on an `EXPIRED` card — swept before its strike was delivered, an earlier
duplicate message, or a card a previous tap expired or re-priced — never gets the generic
"not PENDING" refusal. It gets "⌛ Card #N is no longer live (expired).", plus the next
regular open while the contract's session refuses entries (closed, or outside regular
hours while `session.enforce_rth` is set; omitted if the session read fails, 15 s
bound). It offers **[🔄 Re-evaluate]** only for a configured contract. If another
card for the contract is live, for example a re-priced replacement, the reply names it
("Card #M for SYMBOL is live.") and offers no Re-evaluate. A SIGNAL notification that
retries after the sweep already expired its card is also covered: `send_signal_alert`
checks the signal's current status at delivery time and sends the expired keyboard instead
of Execute/Dismiss (Re-evaluate only if the status is `EXPIRED`).

**Duplicate rule and failed cards.** Scans skip a setup that was already carded for
the same contract, strategy and timeframe within `risk.deduplication_hours` (capped at
4h for 1h setups and 2h for 15m ones). A `FAILED` card does not count: the system, not
the operator, failed to place it, for example through a preflight refusal. The next
scan may therefore card the setup again if it is still valid. Pending, dismissed,
expired and executed cards still suppress repeats, and a failed card still spends
that session's card budget.

**Re-evaluate** (`reval_<signal_id>`, `copilot.reevaluate_signal`) runs a
single-symbol scan (`run_scan(symbols=[contract], budget=ScanBudget.NONE)`) and never
reuses the old signal's levels. The duplicate-signal rule is exempted only for the
expired card's exact setup — `(contract, strategy, timeframe, alpha_version)` — so
the contract's other setups stay deduplicated. It validates synchronously and answers
with a direct reply, not through the outbox:

- only an `EXPIRED` card can be re-evaluated ("Signal #N is STATUS; nothing to re-evaluate.");
- a `PENDING` or `SUBMITTING` card for the same contract refuses it ("A live card for
  SYMBOL already exists (#M).");
- while the session refuses entries (`entry_session_open`: closed, or outside regular hours
  while `session.enforce_rth` is set) it is refused with the next regular open ("Market closed; …"),
  and an unavailable session read with "⚠️ Market session unavailable; try again shortly.";
- once daemon shutdown has begun it is refused ("Daemon is shutting down; try again after
  restart.") before the claim, so the card can still be re-evaluated after the restart.

The last three refusals take no claim and are marked retryable. The Telegram handler
clears the card's keyboard while it handles the tap, then restores the **[🔄 Re-evaluate]**
button for them. A card the sweep struck at the close therefore keeps its button for a
tap after the next open. A claimed request, "already requested", a live card or a
non-`EXPIRED` status leave the keyboard cleared.

It then **claims** the card's single re-evaluation: under the workflow scope lock, in
one transaction, it checks for and inserts the `card_reevaluate/{signal_id}` domain
event (kind `card_reevaluate_requested`). A second request for the same card — a
Telegram callback redelivered at least once, a fast double tap or the CLI — finds the
claim and replies "Re-evaluation of #N already requested." without scheduling
anything. The claim, not the cleared button, is what makes at-least-once callback
delivery safe. The claim is permanent: a re-evaluation that found no setup, found the
scanner busy, or failed is not retried from the same card.

The scan runs as a background task, so the serialized Telegram handler replies at once
("🔄 Re-evaluating SYMBOL… a fresh card or a result message will follow."). It waits
at most 120 s (`REEVALUATE_SCAN_WAIT_SECONDS`) for a running scan. A fresh card is its
own result. "No valid setup … right now" (with the first runner-up reason), "No new
card for SYMBOL: a matching setup was already carded within the duplicate window." (a
setup the recent-duplicate rule suppressed, counted in the scan summary's `duplicates`),
"a scan is running" and a failure are queued as durable outbox messages, never sent
directly.
Daemon shutdown cancels and awaits every in-flight background operator scan —
re-evaluations and `/scan SYMBOL` share one task set
(`copilot.cancel_background_scans()`) — right after the shutdown event, before the
trade stream, Telegram and SDK clients close; a cancelled scan reports nothing.
The Telegram poller stops last, so a request that arrives after the shutdown event
would start a task nothing cancels or awaits. Re-evaluate and `/scan SYMBOL` therefore
refuse once the event is set ("Daemon is shutting down; try again after restart.").

**`/scan SYMBOL` (September 24).** Telegram `/scan` with no argument is unchanged (the
full-universe summary). With exactly one argument (upper-cased; more than one replies
`Usage: /scan or /scan SYMBOL`) it calls `copilot.request_symbol_scan`. Like Re-evaluate,
the serialized Telegram handler runs only cheap checks and replies at once ("🔍 Scanning
SYMBOL… a card or a result message will follow."); everything else, including the
unconfigured-symbol validation below, runs in one background task with the same task
set, 120 s scan lock wait and durable outbox result messages. It logs
`operator_symbol_scan` with `symbol` and `configured`. Direct-reply refusals:

- daemon shutdown already begun ("Daemon is shutting down; try again after restart.");
- a scan of the same name already in flight ("A scan of SYMBOL is already running.");
- a `PENDING`/`SUBMITTING` card for the name ("A live card for SYMBOL already exists (#N).");
- an unconfigured symbol while `universe.dynamic.enabled` is false ("Cannot scan
  SYMBOL: unconfigured symbols need the dynamic universe, which is disabled.");
- the name's session refusing entries (the same `entry_session_open` rule; "Market closed; "
  plus the next regular open), or
  the session read unavailable/timed out (15 s, `TAP_CHECK_TIMEOUT_SECONDS`).

A **configured contract** matches by its `contracts:` key, with or without a futures
`/` (`MES` finds `/MES`). It runs `run_scan(symbols=[contract], budget=NONE)` with **no**
duplicate exemption, so a setup carded within the duplicate window is not re-carded
(the result says "No new card for SYMBOL: a matching setup was already carded within
the duplicate window.");
the NONE budget skips the per-scan, per-session and per-group card caps.

An **unconfigured symbol** is validated in the background task with the
dynamic-universe machinery, never a second rule set. A refusal arrives as an outbox
message ("Cannot scan SYMBOL: …"):

- **Asset filters.** One `ScreenerEntry(source="operator")` runs through
  `select_dynamic` against the Alpaca asset list (the per-date cache; 60 s bound).
  A rejected name is refused with its reason ("…leveraged/inverse fund.", "…not an
  active Alpaca US equity.", "…warrant/right/unit or volatility/option-income
  product.", "…not listed on a major US exchange.", "…not a plain US equity symbol
  (1-5 letters).", and so on). A missing dynamic source or a failed or timed-out asset
  read refuses "asset lookup unavailable; try again shortly."
- **Liquidity reference.** The scan fetches only this one name, so it cannot measure
  the static percentile itself. It uses the newest `dynamic_universe_built` event whose
  `threshold` is non-null, whose `feed` equals the scan-bar feed `market_data.bars_feed` and whose
  `built_at` is within the last 7 days (the age check binds; the reader looks in the
  `scan/<date>` streams of today and the seven previous New York dates, the only ones
  that can hold such an event). Its `reference` block is rebuilt as the
  `StaticReference` for the unchanged `liquidity_gate` (the current
  `min_median_dollar_volume` floor still applies). Without one the request is refused:
  "no recent liquidity reference (the scheduled suggestion scan records one); try after
  the next suggestion scan." A failing journal read reports "Scan of SYMBOL failed; see logs."
- **Scan.** `run_scan(symbols=[SYMBOL], budget=NONE, operator_dynamic=…)` adds the
  synthetic contract as a dynamic name: the fetch and liquidity gating of
  `_gate_dynamic_members` with the journaled reference (median dollar volume over at
  least 20 completed daily bars), native strategies only, no alpha shadow observation,
  `dynamic: true` and `dynamic_source: "operator"` in provenance. It writes no
  `dynamic_universe_built` event. A gated name reports "SYMBOL was not scanned: below the
  liquidity threshold." (or "fewer than 20 completed daily bars", "market data
  unavailable", "below the minimum price").
- **No bar-coverage gate.** A single-name scan fetches no `coverage_reference_symbol`,
  so, exactly as for Re-evaluate, the hourly bar-coverage gate is skipped (the summary's
  coverage note says so and `coverage_gate_skipped` is logged). A scheduled suggestion
  scan would still apply it to the same name.
- **Dynamic cap.** Unlike a configured contract, the operator name still shares the
  one-dynamic-card-per-session cap: under NONE only the `dynamic` group is counted
  (from today's recorded signals) and enforced, so a dynamic card already sent today
  leaves "correlation group already has a card this session" as the result.

Halt, macro lockout, the earnings blackout and every evaluator gate apply unchanged
inside `run_scan`. The scan itself is not limited by the per-scan or per-session
budget, but a card it records counts toward today's derived session budget, which
later scheduled suggestion scans see, and, for an unconfigured name, takes the day's
dynamic slot — exactly like a Re-evaluate card.

**Card rendering.** Every card that carries a `valid_until` (recorded in
`decision_provenance` when the session allows entries at scan/tap time and the provider
reports a timezone-aware close that is still ahead; otherwise the card expires at the New
York date change) shows
"• **Valid until:** HH:MM NY" under the Earnings line, in both the Telegram and
terminal cards. A `REPRICE` replacement additionally prefixes its title with
"🔄 UPDATED CARD (re-priced from #N, first issued HH:MM NY)"; `first_issued_at` is
carried across a whole chain of re-prices, so a twice-repriced card still cites the
original issue time. A legacy card without `valid_until` expires on the New York
date change instead.

**Card wording and expected excess (October 8; v2 October 28).** A card's title reads `📋 SETUP: …`
(it was `🚨 TRADE SIGNAL: …`) in both the Telegram and terminal cards. Directly under the target line
a native card states the **expected excess** of its own `(strategy, timeframe, direction)` from the
latest `card_stats` snapshot in this scope.
- The expected excess is the posterior mean ± its standard error in `net_excess_r_v1`: R against a
  beta-matched SPY control, after a per-name cost of at least 5 bp per side. The posterior shrinks the
  time-matured live record toward a frozen 2021–26 replay prior.
- A second line gives the replay prior (`replay 2021–26: …R over N setups`, or `no replay prior` for a
  key the replay never saw), then the live record. When the live record is mature it shows mature
  candidates (21 or more sessions old) since the key's first decision, with target/stop/timeout rates;
  below the floor it reads `N/MIN mature, not yet decisive`.
- A v1 snapshot from before the deploy, a dry scan, or no snapshot reads `no statistics in this
  scope`; an old snapshot reads `statistics stale (last computed DATE)`.

The block always ends with the italic caveat "Not validated alpha. …". The scan reads the snapshot once; a failed read records `card_stats_error` in
the scan summary and the cards state no statistics. `Macro Check` is the deterministic lockout gate:
a card that reached the LLM passed it, so it reads Cleared whatever the LLM wrote. Contract and
limits: [card evidence](card-evidence.md#evidence-block).

**Evidence.** Every assessed tap appends one `card_tap_assessed` domain event to the
`card/{signal_id}` stream, written after the outcome's state transition: outcome,
tap latency in seconds, price, `r_consumed`, reason, `applied` (whether the transition
took effect: handed to authorization, replacement recorded, or card expired; false
when a conditional update lost a race), `new_signal_id` for a replacement and
`policy_locked` for a versioned alpha card. Retryable refusals are journaled too, with
outcome `unavailable` and the failure reason (price unavailable, checks timed out,
or the failing read's exception type), so read-failure rates are measurable. Taps
refused before any assessment — trading halt, unknown signal, a card that is no
longer `PENDING`, or an invalid tier quantity — are not journaled. A replacement signal's `decision_provenance` additionally records
`reprices` (the old signal id), `first_issued_at`, `tap_latency_seconds` and
`r_consumed`. This is the evidence for how late the operator actually acts on a
card, and whether a late-read card still works; it is a `domain_events` row
(stream `card/{signal_id}`, kind `card_tap_assessed`) like other workflow evidence,
with no dedicated CLI view yet.

**Deploy note.** Outbox `SIGNAL` rows written by this release carry `valid_until` and,
for replacements, `reprices` and `first_issued_at`. An older daemon's
`send_signal_alert` rejects those arguments, so rolling the daemon back below this
release dead-letters such rows. `CARD_EXPIRED` rows (kind `card_expired`, the
session-close sweep's strikes, including the first sweep right after deploy) are unknown
to earlier revisions: `NotificationKind("card_expired")` raises, so the row retries to
DEAD, `delivery` readiness turns false and `doctor --monitor` raises an incident. The card
itself is already `EXPIRED` and taps fail closed. Drain the outbox (`copilot db outbox`
shows nothing queued) before a rollback.

**Budget.** A `REPRICE` replacement does not spend a fresh session-card slot: the
budget counts signals whose provenance lacks `reprices`. Re-evaluate and `/scan SYMBOL`
use the `NONE` budget, since they are explicit operator requests: they need no budget
to issue a card, but the card they record still counts toward that session's budget
for later scheduled scans. `EXPIRED` signals still
count toward the session budget — the budget remains "cards sent today", not
"cards still valid".

**Disabling the cron scans** is a config edit: `scheduler.suggestion_scan_times_et: []`
registers no cron job, so neither an automatic suggestion scan nor the end-of-session
digest runs (`Suggestion scans disabled (no times configured)` at startup). Manual
`copilot scan` and Telegram `/scan` are unaffected. Like every config change it takes
effect only on daemon restart.

A scan whose selection was non-empty but which scanned nothing (every name failed to
fetch, came back with empty frames, or was excluded by the coverage gate) records
**degraded** `scan` readiness with a `0 of N instruments scanned` detail rather than a
healthy observation — a silent whole-universe data failure must be visible in
`/readyz` and `doctor`, not only in the digest.

`scan:` keys and their shipped defaults:

| Key | Default | Meaning |
| --- | ---: | --- |
| `max_cards_per_scan` | 1 | Cards one scheduled scan may send. |
| `max_cards_per_session` | 2 | Cards per New York trading day, derived from recorded signals since New York midnight (this environment and execution mode, excluding quarantined rows). |
| `max_cards_per_group_per_session` | 1 | Cards per correlation group per session; universe sectors are merged into `portfolio.correlation_groups` at load. |
| `max_llm_evaluations_per_scan` | 4 | LLM re-evaluations per scan; spent only when the LLM is in use, so a lower-ranked candidate can replace an LLM rejection. |
| `min_bar_coverage` | 0.8 | Fraction of the reference's active regular-session hourly bars (New York 09:00–15:00 buckets) a name needs to be scanned by strategies. |
| `coverage_sessions` | 10 | Sessions of hourly bars the coverage gate counts. |
| `coverage_reference_symbol` | `SPY` | Reference name; if it is unavailable the gate is skipped and the summary says so. |
| `shadow_ranker_artifact` | unset | Path to a frozen setup-study `ranker.json`, scored in shadow only. A relative path is resolved against the repository root at config load, regardless of the process's working directory. Every scheduled suggestion scan's ranked candidates get a `setup_features_v2` vector, recorded in sent-card provenance (`shadow_ranker`) and in one `scan_candidates_ranked` journal event per scan (`scope=universe`, `trigger=suggestion_scan`); the score is recorded only when the artifact's sha256 and `features_version` verify. It never changes ranking, the budget or any card. |

**News context (October 13).** Each scan that ranks candidates without a timeframe (the scheduled
universe scans, operator `/scan` and `scan --dry-run`; never the intraday job) adds one
`News (context, not a gate)` line to equity cards from one paced Benzinga fetch per symbol chunk and
at most `news.max_scored_per_scan` (6) LLM calls (none on `--no-llm` scans, which keep counts and
headlines); see [news context](news-context.md). Inspect it with `copilot db events --stream scan/<date>
--limit 1` (the `news` key per candidate, universe scans) and `copilot cards outcomes --days 30`
(`news_context`). A fetch or scoring failure shows as `unavailable` or `scoring failed` on the card and
never changes the scan, readiness or the halt state; `news.enabled: false` removes the step.

### LLM gate outage

The native-card LLM gate has a deadline: `llm_gate.timeout_seconds` (default 60, 0 < x <= 180), applied both as
`asyncio.wait_for` and as litellm's `timeout`. A timeout, an exception, a non-JSON or non-object reply, an invalid
approval or a missing LLM API key on an LLM scan (type name `LLMKeyMissing`) is an error, and an error never
approves. During an outage:

- no native card is sent; each affected candidate is journaled with the outcome `llm_unavailable` and an `llm`
  block carrying the error type name (`Timeout` or `TimeoutError` for a deadline), and no signal is recorded, so
  nothing is auto-entered;
- catalog cards (PEAD drift, paper probes and insider watch cards) are still sent, labelled "LLM commentary
  unavailable ({TypeName})";
- the first error opens a per-scan breaker: later candidates in that scan make no LLM call and read
  `LLMUnavailableEarlierInScan`. The breaker resets at the next scan. A breaker-skipped candidate still spends LLM
  budget, so at most `max_llm_evaluations_per_scan` candidates are journaled `llm_unavailable` and the rest read
  `LLM evaluation budget spent`;
- with the shipped defaults a hung LLM provider adds at most about 85 s to a scan: the news scorer's bound
  (`news.score_timeout_seconds`, 20 s, plus its 5 s hard margin; its calls run concurrently) and one gate deadline
  (`llm_gate.timeout_seconds`, 60 s);
- the first scheduled suggestion scan of a New York date whose breaker opens queues one Telegram message, keyed
  `llm-gate-unavailable/{et_date}` and committed with that scan's journal event (as the
  `regime-unavailable/{et_date}` notice is): "⚠️ LLM gate unavailable ({TypeName}) at the {HH:MM} scan: native
  cards are withheld until it recovers; catalog cards are labelled. See logs." ({HH:MM} is the scan's configured
  New York slot). Later scans that day add none; operator `/scan`, `/scan SYMBOL`, Re-evaluate, the swing job and
  dry runs never send it. A `/scan SYMBOL` or Re-evaluate that hits the outage replies "LLM unavailable
  ({TypeName}); try again later." A Re-evaluate still spends the card's one re-evaluation: a later `/scan SYMBOL`
  or scheduled scan considers the setup again once its duplicate window ends. The local log keeps the details:
  the `llm_gate_breaker_open` warning, the evaluator's `LLM evaluation failed` warning with its traceback and, at
  DEBUG, an unusable reply's length and first 200 characters (`llm_gate_reply_unusable`);
- the end-of-session digest reads "LLM vetoes: N; LLM unavailable: N."; unavailable candidates are not listed in
  its "top:" runners-up;
- `copilot cards outcomes` reports mature ones as `llm_gate.llm_errors`, and `copilot db events --stream
  scan/<date>` shows the outcome. Exception text never reaches the card, journal, provenance or notice.

The gate sends `model`, `messages`, `response_format`, `timeout` and `drop_params=False`, with no `temperature`:
`openai/gpt-5.6` with reasoning on only accepts the default, so production has always run at the model's default
temperature and the old `0.2` was dropped silently. No code sets litellm's global `drop_params`; the macro
explainer, doctor and chat graph opt in per call. Running at temperature 0.2 would need reasoning off, a behaviour
change that requires its own prompt evaluation (traces plus the replay harness) first. See
[card evidence](card-evidence.md#llm-gate-identity-and-outages).

### Shadow card ranker

`scan.shadow_ranker_artifact` scores every ranked candidate in shadow only, whether or
not it is configured. Live ranking, the per-scan/per-session/per-group card budgets
and every card sent are governed by `setup_quality` alone; the shadow block never
reorders a scan, blocks or replaces a card, and earns no shadow, holdout or promotion
credit by existing.

Computing and journaling shadow evidence is gated by an explicit `shadow_evidence`
keyword on `TradingCopilot.run_scan`, set to `True` only by the scheduled
suggestion-scan job (`make_suggestion_scan`) -- never inferred from a scan's shape.
The daemon's 4-hourly swing scan, the intraday `non_universe_contracts` job, and an
unrestricted or symbol-restricted `copilot scan`/Telegram `/scan` all leave it `False`
and so neither compute nor journal shadow-ranker blocks, even though the swing scan and an
unrestricted manual scan otherwise share the suggestion scan's shape (no symbols, no
timeframe). The ranked-candidate journal is independent of that flag: every full-universe
scan (no symbols, no timeframe, a budget, not a dry run) journals `scan_candidates_ranked`
and names its `trigger` (`suggestion_scan` | `swing_scan` | `operator_scan`); only the
shadow block stays suggestion-scan only. A symbol- or timeframe-restricted scan is
additionally guarded even if a caller mistakenly passes `shadow_evidence=True`, since only
the unrestricted universe matches the setup study's own population.

What is recorded, and where:

- every sent card from a suggestion scan carries a `shadow_ranker` provenance block
  (`features_version` `setup_features_v2`, the feature vector, `score` when a verified
  artifact is configured, and the artifact's `ranker_sha`);
- one `scan_candidates_ranked` domain event per full-universe scan (`EventKind` in
  `agentic_trader/execution/durable.py`), journaled under stream `scan/{et_date}`
  with `"scope": "universe"` and a `"trigger"` (`suggestion_scan` for the scheduled scan), readable with
  `copilot db events --stream scan/<et-date>`. It carries every ranked candidate that
  scan considered, sent or runner-up, with its entry/stop/target, `setup_quality`,
  `rank`, `outcome` (`"sent"` or the reason it was skipped) and shadow block.

A `live_cross_section` failure because the universe has no completed daily session yet
(every symbol's daily frame empty or too short) is an anticipated, recoverable gap: it
is logged once at WARNING (`shadow_ranker_skipped`) with no traceback, distinct from an
unexpected exception (`shadow_ranker_failed`, ERROR with traceback). Either way every
candidate's shadow block is recorded as `None` and the scan itself is unaffected.

`copilot cards outcomes [--days 30]` is a read-only report over those events (filtered
to `scope=universe`; no other scope is ever journaled today). For each journaled
candidate it fetches 1-hour bars from the decision time to now (raw adjustment, the
configured live feed, paced with the same sliding-window `RequestPacer` the setup
runner uses) and labels the realized bracket outcome with the same `label_bracket` the
setup-outcome study uses (`DEFAULT_MAX_HOLD_SESSIONS=20`,
`DEFAULT_COST_BPS_PER_SIDE=5.0` in `agentic_trader/research/setups/outcomes.py`,
mirroring `config/research/setup-outcomes-v1.json`; the labeler itself is
`agentic_trader/research/setups/labels.py`). It prints counts by outcome (sent versus
runner-up), with rows the labeler cannot yet resolve counted separately: IMMATURE (not
enough elapsed bars yet) and, distinctly, `FETCH_FAILED` (the bar fetch itself raised,
with its reason recorded and summarized by count); each group's base rates and mean
cost-adjusted R; and, per scan, the top-1/top-2 mean cost-adjusted R a picker following
`setup_quality`, the shadow `score` (when recorded) and a random pick would each have
realized, so an operator can see whether either scorer would have out-selected chance (like-for-like
over the shadow-scored scans when any exist; `selection.scans_basis` says which).
It sends no orders or Telegram messages and writes nothing back to the database.

Since L1 of the [stage-attribution plan](alpha-roadmap.md#stage-layering-and-attribution-october-5)
the report also decomposes each outcome. Every **native** candidate the LLM evaluated
carries its recorded `llm` verdict in the journal (`approved`, `rejection_reason`, the
bracket as applied, `applied: true`), and a native card the LLM rejected is journaled with
the fixed outcome `llm_vetoed` (its runner-up reason reads "LLM vetoed: …"). A sent card
carries its `signal_id`, and its `decision_provenance` carries the same `llm_verdict`. A
catalog probe's LLM pass is commentary only (`applied: false`) and its drift cards are not
in `scan_candidates_ranked`, so a probe's verdict lives only in its signal's
`decision_provenance`.

Per row the report adds `market_r`, `excess_r = r_cost − market_r`, `llm_r_cost` (the
cost-adjusted R under the LLM's bracket when it differs from the deterministic one) and
`llm_bracket_edited`. `market_r` is SPY's open-to-close return over the candidate's own
entry-to-exit window, scaled into the candidate's R units: a beta-one, uncosted exposure
control with stated approximations. It uses the nearest regular SPY bars (the first at or
after the entry, the last at or before the exit), raw (unadjusted) prices like the rest of
the report, and zero for a candidate that exits on its entry bar (a gap-at-entry exit holds
no market time). SPY is fetched once per report; when that fetch fails, `market_r` is
empty and `market_exposure.reason` says why.

In the summary, `llm_gate` compares vetoed and approved mean R and counts bracket edits:
`bracket_edited` (at any maturity), `bracket_edit_mature`, and the mean `llm_r_cost −
r_cost` over approved edits (`bracket_edit_mean_delta_r`, the brackets that were sent),
reported apart from vetoed ones (`vetoed_bracket_edit_mean_delta_r`). `market_exposure`
gives sent, runner-up and `journal_only` means with and without the control (`journal_only` is
the swing-scan candidates, which never competed for a card and so are not runners-up;
`counts` and `base_rates` carry the same third class). `execution` covers every sent
card. A re-priced card is followed to its replacement (`final_signal_id`, `repriced`),
whose status, entry order, fill and tap are the ones that count. A card is **entered** when
its signal is `EXECUTED` or any `CLOSED_*`, and **filled** when the broker's
`order_observed` events on its entry order report a fill (the Alpaca limit-bracket path)
or, failing that, its `entry_resolved` acknowledgement itself carried one (the paper
simulator); `fill_source` counts which. Slippage is fill minus planned entry in R, with
the planned entry and stop taken from the card as sent (the signal's `raw_response`, so an
LLM-moved stop or a re-priced entry is the one that traded; `planned_source` says when the
journal had to stand in). The applied tap's age is reported too. Missing fill evidence and
missing signal rows are counted, never zeroed. All of it is descriptive, never a gate.
The report itself never ranks, gates or sizes a card; the one gate derived from the same labels is
`card_policy` (below). The `regime_context` and `recurrence` blocks ([card evidence](card-evidence.md#regime-and-recurrence-context)) bucket mature rows by the journaled VIX regime and macro stress, by the SPY tape derived at each decision (one extra SPY daily request per run), and by each setup's recurrence in the window; the next universe scan after the 2026-10-14 deploy is the first event with a `regime` block.

**Card policy (October 8; v2 October 28).** `card_policy.mode` is the one gate derived from these
outcomes. The code default is `off`. The shipped config is `enforce` at `min_measured_ev: 0.0` (operator
decision 2026-10-30, after `preview` from 2026-10-28); the threshold is posterior expected excess R in
`net_excess_r_v1`.
- **What to read under enforce:** `card_policy_withheld` in `cards outcomes` (summary block
  `card_policy`), the reason on the runner-up (`card policy: expected excess …R over N < …R`). Expect most TREND_PULLBACK 4h cards to be withheld once the key has 20
  mature live rows, since the replay prior is about −0.08R.
- **Known gap:** the always-valid confidence sequence the v2 spec asked for is not built, so daily reads at
  a fixed threshold inflate false withholds. A wrongly withheld key keeps its labels and can recover.
- **Returning to preview:** set `card_policy.mode: "preview"` in `config/config.yaml` and do the controlled
  restart; cards are then sent again and `would_withhold` is journaled.
- **Under `enforce`:** a native candidate whose `(strategy, timeframe, direction)` has at least
  `min_mature_cards` (20) mature labels and a posterior below the threshold is skipped before the
  LLM. Its fixed outcome is `card_policy_withheld`, with runner-up reason `card policy: expected
  excess …R over N < …R`. It spends no card or LLM budget, and the next rank is considered. Insufficient,
stale, unavailable or partial evidence (a key with any bar-fetch failure, `n_fetch_failed`) never
withholds, and a policy-locked card (versioned alpha or paper probe) is outside the policy: it shows
its evidence and its `card_policy` block is null. Withheld candidates stay journaled (every
full-universe scan) and keep being labelled, so a strategy can recover. Since v2 the record counts one
row per setup and New York session (suggestion scans only). A key with an unreadable or unresolved
row is partial and never withholds. A mode change is a config edit plus the controlled restart. See
[card evidence](card-evidence.md#send-policy).

**Book-aware sizing (October 9).** `book_sizing` in `config/config.yaml` shipped `mode: preview` on
October 9 and `mode: enforce` since October 20 (preview week: six journaled factors, all 1.00 against a
one-share book, so enforce changed no size on the day it shipped),
`max_portfolio_daily_vol_pct: 0.008` (0.8%/day of risk capital), `lookback_sessions: 120`,
`min_observations: 60`, `shadow_optimizer: true`; equities only. Quote `"off"` in YAML. Preview
journals the factor and shows `📐 Book: portfolio vol X% → Y%/day with this card (budget 0.80%; size
×F)` (with ` — preview, size unchanged` when F < 1) without changing size; `enforce` scales every
tier and is an operator decision after reading the journaled factors; a mode change is a config edit
plus the controlled restart. `copilot cards outcomes` (summary block `book_sizing`) counts decisions by
status and compares the mean cost-adjusted R of would-scale versus other rows. There is no new
readiness component or incident: a covariance failure or timeout is a journaled `unavailable` decision
(exception type name as the reason) with `book_sizing_*` log events (`book_sizing_prepare_failed`,
`book_sizing_rule_invalid`, `book_sizing_shadow_failed`, `book_sizing_shadow_mismatch`), and never
blocks a card. After deploying, verify that the first scan's card provenance
(`decision_provenance.book_sizing`) shows a `status` (not only `not_applicable`) and that the next
`cards outcomes` run has a `book_sizing` block. See
[card evidence](card-evidence.md#book-aware-sizing).

**Card statistics worker (October 8; v2 since October 28).** The daemon runs `card_stats` beside the
research workers: once per New York date after `card_policy.stats_time_et` (08:30), outside the
suggestion-scan windows and while no scan is running, it reads the `scan_candidates_ranked` events of the
last `card_policy.stats_window_days` New York dates (shipped 180) and labels the suggestion-scan population:
scheduled `suggestion_scan` universe scans only, without broad index ETFs or the prior's excluded symbols
(BIL, SHY), malformed candidates counted and dropped, and one row per contract, strategy, timeframe,
direction and New York decision date (the earliest scan kept). Hourly bars come from the scan-bar feed;
beta and per-name cost come from SIP daily bars whose every read ends 16 minutes before the run, because
the subscription refuses SIP history that ends now. It appends one `card_stats_snapshot` event under
`card_stats/net_excess_r_v1/{et_date}` (`copilot db events --stream card_stats`). `/readyz` includes
`card_stats` with a four-day limit, so weekends and holidays stay ready. After a restart on a day without a
snapshot, the first poll observes `labelling N scan events` and then labels before it reports `recorded`.

A failed run writes nothing and turns `card_stats` not ready. The detail is
`CardStatsUnavailable: MESSAGE`, which carries fixed text and exception type names only (any other error
shows its type only; the log has the messages):

- `card statistics prior unavailable: REASON`: the frozen prior did not load, so no bar is read. REASON is
  a fixed phrase (`prior digest is not configured`, `prior file not found`, `prior file unreadable`,
  `prior digest mismatch`, `prior file invalid`, `prior version mismatch`, `prior unit mismatch`,
  `prior constants differ from the code`). Check that the file at `card_policy.prior_path` exists in the
  installed checkout and that `shasum -a 256` of it equals `card_policy.prior_sha256`.
- `the market proxy hourly read failed: TYPE`: the SPY hourly read failed.
- `every daily bar fetch failed for N candidates: TYPE`: every SIP daily read failed (SPY's, or every
  symbol's) for the rows whose hourly read succeeded.
- `every bar fetch failed for N candidates: TYPE`: every hourly read failed.

The worker retries on the next poll. The component stays not ready with that detail for the rest of the
New York date, including the idle polls around the scan slots, until a poll finds or records today's
snapshot. Until then cards read the previous snapshot. On deploy day that is a v1 snapshot, which cards
render as `no statistics in this scope`. After that, the previous v2 snapshot serves until it is four days
old, and then cards say `statistics stale`. A shutdown during a labelling run records nothing, but process
exit waits for the labelling thread's provider reads to finish. Details:
[card evidence](card-evidence.md#card-statistics-snapshot).

**Corporate-actions worker (October 11).** The daemon runs `corporate_actions` beside the research
workers: once per New York date, outside the suggestion-scan windows, it fetches Alpaca corporate
actions for the configured universe, held equities (tracked and broker-held) and
`corporate_actions.extra_symbols` over a `process_date` window of 45 days back and 120 ahead, and
appends one `corporate_actions_captured` event only when the content or the symbol set changed, plus one
`corporate_actions_checked` event per run (`copilot db events --stream corporate-actions/capture
--limit 1`). `/readyz` includes `corporate_actions` with a four-day limit
(`corporate_actions.max_age_seconds`), so weekends and holidays stay ready. A failed run (a provider
chunk, a normalisation error, more than `max_symbols` or `max_actions`) writes nothing and turns the
component not ready; its `/readyz` detail is the exception type name only (the log has the message).
The worker retries on the next poll, and the previous capture serves every consumer until it is four
days old, after which consumers report `stale` and never refuse. The entry rule shipped
`entry_block: preview` on October 12 and `enforce` since October 20 (preview week: nine journaled
blocks, zero `would_block`, three `uncovered` dynamic-universe or drift cards that the rule can never
refuse). Details: [corporate actions](corporate-actions.md).

Switching live ranking away from `setup_quality` to a shadow score is an operator
decision, not something this report or the shadow block can do by itself. It needs a
frozen study holdout result plus enough measured evidence from this report and `alpha
forward`, applied through an explicit config change and the documented restart
procedure — exactly like promoting any other alpha.

Fetch scaling lives under `market_data:`: `scan_concurrency` (8) bounds the copilot's
read pool and `max_requests_per_minute` (150) paces provider reads below the 200/minute
IEX limit.

Paper desk caps that ship with this universe: `portfolio.max_concurrent_positions: 8`,
`portfolio.max_correlated_positions: 2` and `sizing.max_trade_notional_cap: 7500.0`.
The total notional ceiling, asset-class caps and the 2% aggregate stop-risk budget are
unchanged. A `PENDING` card reserves no capacity; these caps are enforced at Execute. The
scan, the tap gate, re-pricing and admission all judge these caps with the shared rules in
[risk policy](risk-policy.md), each against its own book.

**Sector correlation groups now bound the book per sector.** Every universe entry
carries a sector, and those sectors are merged into `portfolio.correlation_groups` at
load, so each group is a sector rather than a handful of index proxies. The
`correlation_group` rule counts the book's positions in the group that share the new
entry's direction against `max_correlated_positions` (an opposite-direction hedge is
allowed), so the paper cap of 2 means at most two same-direction positions per sector;
with `max_concurrent_positions: 8` a full single-direction book (native cards are
long-only) spans at least four sectors. The scan and admission run this one rule, each
on its own book (the scan: open positions plus this scan's cards; admission: open
positions plus reservations), and refuse with the same text, e.g. `Correlation group
'us_broad_market' already has 2 LONG position(s) (SPY, VOO); max 2.` Group members match
case-insensitively and with or without a futures `/`. See [risk policy](risk-policy.md).

**Rollback** is a config edit: `universe: {}` restores the 13 explicitly configured
contracts, and `non_universe_contracts` then equals the whole contract set.

**Config changes take effect only on daemon restart**, through the documented
[controlled maintenance and restart](#controlled-maintenance-and-restart) procedure.

**Watch list for the first two sessions after deployment.** Read the digest (and
`copilot db outbox`) and check, before changing `max_cards_per_session` or the
universe:

- scan duration — the fetch phase is about total HTTP requests divided by
  `market_data.max_requests_per_minute` (about 6 minutes at 150 for ~160 names; every page and retry counts).
  A single read takes about pages x `scan_concurrency` x 0.4 s of pacer time, so raising `scan_concurrency`
  adds no throughput and can push multi-page reads toward `bar_read_deadline_seconds` (at 16, a 5-page read
  reaches 30 s);
- price reads — `fetch_latest_price` GETs are paced too (since 2026-12-01): during scan minutes each waits up
  to about 3-4 s. A worst case (a failed latest-trade read, the latest-bar read and one 429) is about 11 s,
  past the 10 s price deadline, so that read falls back to yfinance; rare once 429s are about 0;
- fetch failures — expect a handful of thin research-cohort names; a broad failure
  set means entitlement or throttling, not data quality;
- coverage exclusions — thin names correctly dropped from strategy scanning;
  alpha-shadow observation still records them;
- cards sent versus runners-up — whether the budget or the gates are binding;
- instruments scanned versus selected — the digest's `N scanned` and the `scan`
  readiness detail; `0 of N instruments scanned` is a data failure, not a quiet market.

`market_data.max_requests_per_minute` paces **the scan fetcher only**, per HTTP request
([scan bar source](#scan-bar-source-and-pacing)); the daily
card-statistics labeller applies the same number through its own separate pacer and
never starts inside a suggestion-scan window or while a scan is running. Other workers
share the same provider feed — the prospective daily-panel worker, the forward
observers and the one-minute position monitor — so the real per-feed request rate is
the sum of all of them, and the 150/minute setting is headroom under the 200/minute
IEX limit rather than a process-wide ceiling. A process-wide per-feed pacer is a
[roadmap follow-up](alpha-roadmap.md); until then, treat a burst of provider
throttling during a scan as evidence about the *combined* rate.

## Configuration and state

Production `load_config()` merges YAML, `.envrc` values and environment overrides,
without modifying the process environment. Explicit environment values (even empty
ones) win. `COPILOT_ENV_FILE=''` disables dotenv. `COPILOT_CONFIG` selects a YAML.

Database precedence: `DB_PATH` → `DATABASE_URL` → explicit `DB_NAME` → YAML →
production default. Neither the shipped YAML URL nor the production default names a
database user: asyncpg takes it from `PGUSER` or the account running the daemon. To name
one, set `DATABASE_URL` in `.envrc`; never commit a user or password to the YAML. `--db-path` accepts a URL or SQLite path; `--db-name` explicitly
selects a SQLite sandbox. There is no automatic SQLite failover. `data/signals.db`
is historical and must not be mistaken for the current PostgreSQL database.

Head migration is `008_alpha_pipeline`. `signals`, `system_state` and
`audit_events`, `close_requests`, `work_items`, `domain_events`, `order_projections`,
`workflow_locks`, `activity_projections`, `ledger_checkpoints`, `incident_projections` and `alpha_projections` hold trading and
operational state. Construction currently checks
migrations, even for informational copilot commands. Back up PostgreSQL before
schema or historical repairs. Do not use `db clear` to fix contamination: quarantine
preserves original evidence and removes rows from operational queries.

## Broker accounting and reports

`copilot positions` and `/positions` use one Alpaca account snapshot for quantity,
average entry, current price and unrealized P&L. Source/retrieval time and tracking
mismatches are shown and audited. Broker-only positions are displayed once. A
failed snapshot reports an error; another feed or zero is not substituted.

`/perf` and `copilot perf` separate reconciled account performance from tracked
full-close statistics. The account section includes partial/external fills and
signed fees/income, uses broker cost basis and withholds realized totals on
cash/inventory mismatch, unsupported activity or stale/failed imports. Telegram
uses the timestamped worker cache; CLI `perf` refreshes it read-only first. The
60-second accounting worker has a separate current-run readiness check. This is
all available history, not account-day return or tax accounting. See the
[ledger contracts and recovery commands](account-ledger.md).

A fill that lands mid-import, with the account holding it before the activity feed does,
makes the importer read the whole import again under the same lock. It reads up to
`accounting.import_attempts` (3) times, 2 s apart, and commits only the last read; the log
line `ledger_import_retried` marks each re-read. A committed `ledger_checkpoint` with
`Broker accounting changed during import` means the account was moving during its read:
either the reads ran out, or the read also had an issue a re-read cannot clear and was
committed at once. `Activity feed behind a recent account change` means the reads ran out
with the account settled but the feed not caught up. Expect the next refresh, within
60 s, to be clean. A real mismatch persists past it without either note. An entry refused
in that window (`account risk unavailable` or `admission evidence unavailable` in
`auto_entry_attempted`) is not attempted again automatically.

Tracked metrics still require exact entry/exit IDs, actual full fill prices and
chronological order; quarantined/unverified signals are excluded. Account-level
partial realization does not assign partial exits to a signal by symbol.

Alpaca manual close submits an order and waits for confirmed fill accounting.
A requested `exit_price` cannot become brokerage profit. Panic persists the halt
first and requests closes; inspect broker positions for pending or failed exits.

## Safe verification

```bash
launchctl list | rg 'com\.agentictrader\.'
curl --fail --silent --show-error --max-time 5 http://127.0.0.1:9108/healthz
curl --fail --silent --show-error --max-time 5 http://127.0.0.1:9108/metrics
uv run copilot db current
uv run copilot db audit --limit 20
uv run copilot positions
```

`/healthz` proves liveness; `/readyz` and `copilot doctor --readiness` assess passive
current-run freshness. `copilot doctor` and `launchd.sh health` perform active CLI
diagnostics, including migrations and an LLM request. HTTP `/healthcheck` is removed. A separate
`copilot metrics` instance does not contain the running daemon's metrics.

A completed session or macro policy check records scan progress even when it
pauses entry alerts. Read the scan detail to distinguish a policy-gated check from
instrument evaluation; this does not establish price/calendar freshness or waive
entry restrictions. Failed macro checks and dry scans cannot record healthy scan
progress. Reconciliation, broker stream and Telegram freshness remain independent.

```bash
uv run copilot scan --dry-run --no-llm --symbols IWM
uv run copilot test-alert
```

A dry scan has an empty temporary database and simulated portfolio, no Telegram,
no broker connection/execution and no monitoring. Market-data calls still occur.
`test-alert` previews locally. Explicit `test-alert --send` requires a different
`TELEGRAM_TEST_BOT_TOKEN` and `TELEGRAM_TEST_CHAT_ID` and sends a labeled,
non-actionable message without persistence. Never test order buttons using real
production signals merely to check connectivity.

## Controlled maintenance and restart

1. Finish isolated tests, type/lint checks and `uv run pre-commit run --all-files`.
   Commit/merge in an isolated worktree so the daemon's startup revision is identifiable.
   Supervisor scripts execute directly from the installed checkout every minute;
   pause services before pulling the merged code into that checkout.
2. For a brief ordinary restart use `./scripts/launchd.sh restart`. For a maintenance
   pause, unload the watchdog first, then the daemon. A plain `stop` is not durable
   while the watchdog is loaded. Preserve the installed plist files.
3. Update the installed checkout to the reviewed merged revision and back up PostgreSQL.
   Apply migrations/validated data repair. Keep original rows/snapshots; run the
   incident repair tool in preview mode before `--apply`.
4. Reload the daemon and then watchdog. The installed launch agents reside under
   `~/Library/LaunchAgents/`; use `launchctl bootout/bootstrap gui/<uid>` with their
   exact labels/plist paths. Editing `scripts/launchd.sh` does not regenerate plists.
5. Verify the new PID and `runtime_started` audit event match the committed revision;
   verify `/healthz`, recent reconciliation, Alpaca paper account access, Telegram
   bot identity/command registration, and the shared position report.

Notifications enqueued by this revision carry a `probe_risk_cap` argument, so
rolling BACK to an earlier revision with such a notice still queued would
dead-letter it; drain or inspect `copilot db outbox` before a rollback.

The native-daily entry-expiry change (`--entry-policy` on `alpha mine`) once required
regenerating the miner plist; the scheduled miner is now retired, so the pinned
`--entry-policy gtc` job no longer exists. See [trade lifetimes](alpha-trade-lifetimes.md#native-daily-one-session-entries-semantics-version-5).

Do not restore old code against a newer schema without checking compatibility.
Quarantined records can be reviewed/restored with an audited migration; they were
not deleted. Keep broker-held protective orders in place during a daemon restart.

## Tier-1 calendar renewal

The macro lockout's authoritative schedule is a static file, `config/calendar/us-tier1-vN.json`
(FOMC statement and press conference, CPI, PPI, Employment Situation), pinned in `config.yaml`
by `risk.macro_calendar_path` and `risk.macro_calendar_sha256`. A merged version is immutable.
`macro_calendar` readiness degrades 30 days before its `valid_through`
(`risk.macro_calendar_renewal_days`), so the monitor's incident asks for the next version
well before it expires. Renew it as follows.

1. Build `us-tier1-vN+1.json` from the Fed's FOMC calendar and the BLS CPI, PPI and
   Employment Situation schedule pages. Each event's `source_url` is the page its date came
   from. Re-check every `tentative` FOMC date (the Fed confirms each meeting at the one
   before it). `valid_through` is the shortest series' last listed date, and
   `series_last_listed` records each series' last date. Do not invent dates or times.
   `valid_from` must be on or before the deploy date: before it the static status reads
   `expired`, so the lockout is unverified until then.
2. Run `uv run pre-commit run --files config/calendar/us-tier1-vN+1.json` so the file's
   bytes settle, then `shasum -a 256` it. Pin the new path and digest in `config.yaml`.
3. Deploy in the usual pause order (watchdog, then daemon) and confirm
   `doctor --readiness` reports `macro_calendar` ready.

A release that moves or is cancelled (as in the 2025 shutdown) also means a new version:
never edit a merged file. An expired or invalid calendar leaves the lockout unverified;
with `risk.macro_calendar_unknown: open` that is labelled, never refused.

## Logs, audit and monitoring

- `data/copilot.err.log`: JSON application logs with UTC time and process run ID.
- `data/copilot.log`: printed cards; `data/watchdog.log`: process checks and readiness reports; `.err.log`: probe errors.
- `data/alphaminer.log` and `.err.log`: historical output of the retired scheduled miner.
- `audit_events`: signal creation, exact fill changes, stream and REST evidence,
  valuations, close submissions/completions, notification message IDs/results,
  quarantine/restoration, and source revision at daemon startup.
- Prometheus includes active positions, fills, entry-fill synchronization and
  existing scan/data metrics. Scrape the daemon at `:9108/metrics`.

Alembic preserves logging configuration; Telegram token URLs are redacted and
HTTP transport info logging is suppressed. Never commit credentials, raw logs,
DB files or private incident snapshots. Operational audit is complemented by the schema 005 event journal and transactional
notification outbox. See [durable workflows](durable-execution.md) for recovery,
readiness, dead-letter requeue and deployment checks.

## Alternative deployment

Docker Compose defines PostgreSQL and copilot services with persistent PostgreSQL
storage and healthchecks. Configure credentials and `DATABASE_URL` explicitly;
review port exposure and default example passwords before using it on a server.
Do not start Compose on this desk alongside launchd.

```bash
docker compose up -d --build
docker compose logs -f copilot
docker compose exec copilot copilot db current
```

For systemd or another supervisor, run the same `copilot daemon` command with one
process, an explicit working directory/environment, persistent DB storage and restart
policy. Review data/Telegram freshness in addition to process health.

## Polling freshness and event-loop stalls

Run `uv run python scripts/verify_runtime.py` after restart. Besides broker/report
agreement, it checks the running daemon's successful-poll timestamp and poll-health
gauge; a separate `getMe` request alone cannot establish poller health.

Telegram request retries and timeouts live under `telegram` in YAML. Poll errors
are recovered by the SDK and audited with recovery/periodic success. Every handler
records update ID and lifecycle; request audits retain delivery outcome/message ID.
No handler or trade action is automatically replayed. A lost Telegram HTTP response
may produce a duplicate message on retry. Slow interactive commands still queue
later commands because handler execution remains serialized.

The generic event-loop monitor exports lag and records `event_loop_stall` above
`telemetry.event_loop_warning_seconds` (default 2s), sampled every
`telemetry.event_loop_sample_seconds` (default 1s). Consult those records alongside
poll/command audits when a command appears delayed. Market-data, simulation quote,
correlation and research computation boundaries now offload blocking work.

## Operator report checks after deployment

After restart, verify the registered menu contains `/macro` and no `/regime`.
`/macro` includes combined volatility/macro filters and published-data dates;
`/explain_macro` is educational. `/gex` discloses missing-chain fields and requires
a real spot quote. `/positions`, `/perf` and conversational position queries share
broker-backed valuation. Backtest defaults come from loaded configuration.

`scripts/verify_runtime.py` checks the clean source revision against the running
startup audit, Alpaca paper access and exact position parity, Telegram identity,
menu and actual daemon poll freshness. Account reconciliation is read through
`AccountLedgerService.current()` using the daemon's fresh persisted report; the
verifier never starts a competing activity import. Missing, stale, failed or
unreconciled evidence fails verification. It sends no messages or orders. `/healthz`
is liveness; successful read checks do not exercise order submission.

### Scheduler startup timing

Telegram/metrics initialize before immediate jobs receive their first deadline.
`scheduler.misfire_grace_seconds` defaults to 60; jobs coalesce delayed executions
and allow one concurrent instance per job. This prevents initialization latency
from silently skipping the first scan/monitor run. The deployment log review
reproduced a 1.5-second delay exceeding APScheduler's former one-second default.
The suggestion-scan cron jobs alone use the wider
`scheduler.suggestion_scan_misfire_grace_seconds` (default 1800) and notify the
operator when a slot is still dropped (see [suggestion scans](#suggestion-scans)).

Old Telegram messages can retain removed callback names. Use `/help` or the current
command menu for `/macro`; historical `/regime` buttons are no longer active.

## Coordinated close and flatten

`/close <id>` / `copilot close <id>` close one tracked position; the CLI no longer
requires a simulated price. `/flatten` / `copilot flatten` preview all open Alpaca
positions. Submit with `/flatten confirm` or `copilot flatten --confirm`.
`copilot flatten --dry-run` and `copilot close <id> --dry-run` are read-only, including
when `--confirm` is also supplied. Preview is informational; confirmation reads a
fresh snapshot. No Telegram test message or order is needed to validate registration.

Both operations preserve the existing trading halt. Flatten operates on positions
present in the account snapshot, including broker-only positions; it cancels orders
on those symbols only. Unfilled entries in other symbols remain active. An account
snapshot can change during execution: inspect each result and `/positions` afterward.
Tracking ambiguity, mismatched cost basis/quantity/direction, partial entries/exits,
working market orders and unconfirmed cancellations block a new close. A failure
on one symbol does not prevent attempts on the other symbols. Untracked closes do
not invent tracked entries or trade statistics. Their actual executions are included
in account-level `/perf` reconciliation.

For ordinary equity close/flatten requests the broker clock must indicate regular
trading hours before any cancellation; after-hours requests retain protection.
Direct replies and durable result notices include the same refusal reason, the
broker's next regular open in UTC, and a prompt to retry during regular hours.
No close is queued by an ordinary closed-session refusal; the trading halt is unchanged.
Panic explicitly retains its emergency policy: cancel orders, permit market exits
queued for the next session, and persist the halt. A queued order is not a confirmed
liquidation.

Alpaca OPEN queries omit held bracket stops, even with nested results. The adapter
expands exact entry/order groups and confirms every active leg. For broker-only
brackets it resolves the working exit ID against bounded nested history; missing
or ambiguous group identity refuses the close before cancellation. The
workflow checks the clock again before submission; if the market closes or the
broker fails after cancellation, protective orders may already be removed. The
response explicitly reports that condition: inspect the account and restore
protection or close through the broker as appropriate. No automatic restoration
or blind close retry is attempted after an uncertain mutation.
Cancellation attempts are audited before DELETE, so even a lost cancellation
acknowledgement carries this protection warning. Only a pre-mutation refusal may
say existing protective orders were left unchanged by this request. External SDK
errors expose their type/HTTP status, not raw broker response text.
After cancellation is confirmed by ID, a listed order from the same cancelled group
that reads terminal by ID is a stale listing and is ignored (audited once as
`stale_open_order_list`); an unknown order ID still refuses.

`close_requests` persists a UUID client order ID before broker mutations. A partial
unique index allows only one active request per environment/account mode/symbol,
including requests from another CLI process. Statuses are `claimed`, `submitted`,
`unknown`, `completed`, `failed`; terminal history is retained. Minute monitoring
and subsequent commands recover exact client IDs and attach broker exit IDs to
tracked signals. Confirmed full fills drive normal trade accounting/notifications.
Confirmed unfilled cancellation/rejection permits a later explicit request;
partial or ambiguous outcomes retain exclusivity. A crash before submission can
leave a `claimed` request without a matching order: it is intentionally not expired
or replayed automatically. Review broker orders and the audit trail before an
operator repairs that request; elapsed time alone does not prove no order exists.

Audit events `close_request`, `close_broker_step`, and `flatten` record intent,
request/order IDs, cancellation confirmation, submission, recovery and per-symbol
failures. They complement `exit_order_submitted`, reconciliation and Telegram
handler/delivery audits. `execution.close_cancel_timeout_seconds` (default 10) and
`execution.close_cancel_poll_seconds` (default 0.25) control cancellation polling;
SDK calls run off the event loop. These are not guarantees of broker HTTP latency.

### September 17 close-message investigation

The requests at 13:06:55 and 13:07:17 UTC were refused before any cancellation:
Alpaca's clock reported the next regular open at 13:30 UTC. Both Telegram handlers
completed and their direct replies and outbox messages received HTTP 200 responses.
The durable result notice had omitted the useful market-closed explanation and
showed only a request ID and `failed`; it now includes the symbol and full safe
explanation. Private audit evidence is retained outside Git. Loopback SDK and
isolated database regressions cover both commands, post-cancellation session closure,
lost cancellation acknowledgements and broker-error redaction; these test results
are separate from subsequent deployment verification.

Deployment checks must verify `/flatten` in default, private-chat and operator-chat
command scopes, the chat menu button, current daemon revision and poll freshness.
`scripts/verify_runtime.py` performs these checks without messages or orders.

### November 12 BLK holding close

The 20-session holding close of BLK (signal #47) cancelled both bracket legs and read
both terminal by ID, then refused at 20:45:16.94 UTC because Alpaca's OPEN order list
still listed the cancelled take-profit leg about 0.7 s after the by-ID read. No close
was submitted, the position stayed unprotected and new risk halted for review. The
post-confirmation re-check now reads each listed order of the cancelled group by ID
and treats a terminal one as stale; unknown, filled or non-terminal orders still
refuse with the same texts, and the reserved-quantity check still gates submission.
Design: `docs/superpowers/specs/2026-11-13-close-stale-order-list-design.md`.


### Broker transport and stop replacement

Broker HTTP calls have a per-attempt timeout (`execution.broker_request_timeout_seconds`,
default 10 seconds). GET retains the SDK retry policy; POST/PATCH/DELETE are not
replayed automatically. An uncertain entry records `entry_submission_unknown`,
leaves its signal `SUBMITTING`, and halts new entries. Inspect `entry_submission`
audit for its client ID, retrieve that exact Alpaca order and reconcile its state
before resuming. The entry worker and monitoring perform exact client-ID lookup recovery; neither
404 nor elapsed time permits resubmission. Do not reset a claim after a timeout.

Stop changes resolve the exact bracket and replacement chain, then read back the
working price before updating storage or sending a ratchet alert. A pending/failed
replacement preserves the previous local stop and original thesis/risk. Review
`stop_replacement` request/result events and `stop_updated` for acknowledged changes.
`execution.stop_replace_timeout_seconds` defaults to 10 seconds. Native bracket
fills and minute reconciliation continue independently of Telegram response delivery.

Alpaca's trading API allows 200 requests a minute; a 429 is logged as the
`alpaca_get_rate_limited` event (it marks a 429 or 504 GET retry, and data-API GETs
log it too; trading-API load shows in the `/v2/orders…` paths). Replaced orders never change, so the adapter keeps
them in an in-process LRU memo (`ALPACA_REPLACED_ORDER_MEMO_SIZE`, 4096): a stop chain
costs one read of its live tail per walk, and nested parents are still read every pass.
After a restart the memo is empty, so the first walk reads every hop once. See
[trading-API order reads](trading-api-order-reads-2026-12-04.md).

See [Alpaca contract review and integration coverage](alpaca-integration-review.md).

### Repeated trailing-stop notices

One position may generate many valid notices as its stop tightens. The monitor
runs every minute and on broker-stream wakeups; `trail_step_ticks` controls the
minimum proposed stop improvement. A short stop ratchets downward, a long stop
upward. The current non-alpha implementation uses recorded initial risk distance
for its trigger/trail calculation; the named ATR/high-water policy mismatch remains
in the [architecture review](architecture-review.md#remaining-findings-ranked).

The operator explicitly prefers **every confirmed stop-change notice**. Keep that
cadence; do not raise the broker ratchet threshold merely to quiet Telegram.
For suspected duplicates, correlate `stop_replacement` request/result, `stop_updated`,
the notification work item and `telegram_request.outbox_id`. An outbox attempt alone
does not establish one Telegram HTTP attempt; inspect transport retries/message IDs.

The September 16 IWM investigation found 12 strictly tightening, broker-confirmed
changes and 12 successful first-attempt Telegram sends, each with a distinct message
ID. Exact Alpaca bracket retrieval agreed with the current stored stop. No duplicate
delivery or reset loop was found, and no protective order or notification policy was
changed for the investigation. Raw snapshots remain private. A stop price is a trigger,
not a guaranteed realized gain; broker fills remain authoritative.

## Current schema and monitoring verification

Apply head migration `008_alpha_pipeline` after the backup and controlled
pause. Verify `/readyz` includes fresh successful accounting, reconciliation,
worker/delivery and Telegram observations. `db ledger` should show no issues and
zero quantity differences. The runtime verifier must match the clean source
revision and current run; keep its output private.

The watchdog now consumes passive readiness and persists debounced incidents,
including dead-letter failures, through the shared journal/outbox. Inspect
`copilot db incidents`, `copilot db outbox` and recent watchdog output. A running
unready process is alerted, not blindly restarted. Default startup/failure grace
is 120 seconds; recovery is 60 seconds. See [monitoring policy and recovery](operational-monitoring.md).

Only redundant successful blank-detail health observations older than 30 days are
compacted, in hourly batches of at most 1000. Failures, recovery boundaries, latest
observations, financial/order/incident events, audit traces, work records and dead
letters are retained. Preview with `db retention`; `--apply` compacts one batch.
Local files and durable financial/audit history still need capacity planning,
backups and a tested archive/log-rotation policy.


## Alpha pipeline deployment

Back up PostgreSQL, apply schema `008_alpha_pipeline`, and explicitly import
`config/promoted_alphas.yaml` using `copilot alpha import` once. This retains four
historical hypotheses in shadow, discarding their unverified promotion claims.
Existing positions remain monitored with their original protection. No new alpha
is activated by the migration/import. Confirm `alpha list`, `alpha status` and the
`alpha_registry` readiness component after the first scan. `/alphas` uses the same
registry. See [pipeline contracts](alpha-pipeline.md) before any qualification.

Private research artifacts live in `~/.local/state/agentic-trader/research` with
atomic writes and mode 0600. Retain them with the journal for reproducibility.

`alpha replay` is a read-only Alpaca data diagnostic, but intentionally writes its
attempt and inspected-period exclusion to the configured research journal before
provider access. It starts no daemon/poller and submits no orders or notifications.
Retain failed results as well as successful ones; no automatic retry, feed fallback
or promotion is performed. See [session replay](alpha-session-replay.md) for its
private artifact contract and remaining live-clock limitations.


### Prospective session data observer

The existing daemon now owns the [forward data observer](alpha-forward-observations.md).
Desk YAML enables SPY/15m on the configured stock feed, sampling around observed
session closes. It is independent of trading scans and does not emit signals or
routine Telegram messages. `alpha status` exposes capture results; `/readyz` includes
current-run `alpha_observer` progress. A healthy idle collector is not evidence of
complete prices. Check capture coverage/status and metrics separately. After a
post-close deployment, retain that no forward sample exists yet; do not backdate a
historical fetch to pass verification. No schema change or alpha activation is needed.

### Sleep and wake

**Market-hours awake agent.** `com.agentictrader.awake` runs `scripts/awake.sh` at load and
every 15 minutes from 15:00 to 23:45 local time on weekdays (no `KeepAlive`); the quarter-hour
cadence keeps the minutes right after the 09:30 ET open covered whatever the local offset is. The script computes
the window in `America/New_York`, never in local offsets, so US/local DST differences are
absorbed: on a New York weekday between 09:15 and 16:30 it execs
`/usr/bin/caffeinate -i -s -t <seconds until 16:30 ET>`, otherwise it exits silently.
`-i` prevents idle sleep (also on battery); `-s` prevents system sleep but only while on
AC power, so a laptop on battery can still sleep on lid close or low battery. Market
holidays are not detected; the host simply stays awake that day. Overlapping assertions
from repeated runs are harmless. Output goes to `data/awake.log` and `data/awake.err.log`.
Install with `./scripts/launchd.sh install-awake` (remove with `uninstall-awake`; `status`
lists it). The plist is generated by the installed checkout's `launchd.sh` and loaded during
the usual controlled restart procedure; editing the script does not regenerate it. It
changes no trading behaviour. The incident alert window (`operations.quiet_hours`, weekdays
09:15-16:30 ET) should stay aligned with this script's window.

launchd supervises process exits; the daemon itself does not keep this Mac awake. During sleep,
scans, reconciliation, notifications and collection pause; dark wakes can generate
transport failures and scheduler misfires. A suggestion-scan slot dropped past its
grace queues a `suggestion-scan-missed/…` Telegram notice (delivered once the host
is awake), and a 10:35 scan that reaches its PEAD decision more than 15 minutes
late journals that decision skipped. After a full wake, inspect current-run
`/readyz`, watchdog progress and `scripts/verify_runtime.py`. The same healthy process
may resume and reconnect without a restart. Restart only if recovery fails, preserving
evidence and the single-poller rule. Broker-held protection remains at Alpaca while
the host sleeps, but local trailing/monitoring cannot run. Continuous paper operation
requires an awake host or an always-on deployment.

New session alpha versions use [explicit decision windows](alpha-session-decisions.md)
but remain blocked from activation and entry admission. The native scan schedule and
forward collector are unchanged; a healthy collector is not evidence of deployed
session strategies or of complete forward samples.

### Forecast research operations

`alpha benchmark` runs explicit-horizon forecast diagnostics against saved discovery
data. It charges trials and retains private artifacts through the shared journal;
it sends no orders or notifications and does not change the weekly miner cadence.
See [forecast benchmarks](alpha-forecast-benchmarks.md). Run research outside the
daemon; broader worker-resource isolation remains a roadmap item.

`alpha benchmark` supports explicit `--label`/`--feature` and optional per-side
`--cost-bps` scenarios. These are charged daily bar-price payoff diagnostics with
no promotion or broker-fill claim; see [timing/cost contracts](alpha-forecast-policy.md).


### Durable candidate decisions

Use `uv run copilot alpha forward --days 7` (JSON) or Telegram `/alphas` for the
[read-only cohort report](alpha-forward-evidence.md). Missing/truncated history is
explicit; measured receipt lag includes configured delay and polling. `/readyz`
continues to measure worker freshness separately from successful data/scoring.

The daemon also owns the [receipt-aware diagnostic evaluator](alpha-session-decisions.md#durable-diagnostic-worker).
`alpha_pipeline.decisions` bounds its universe/history/work; `alpha_decisions` readiness
is separate from capture quality. Immutable claims/cursors/results use the existing
journal and private `forward-decisions` artifacts. A healthy worker with no eligible
version-3 candidates is idle, not evidence of a forward score. No promotion, orders,
qualified shadow credit or synthetic Telegram messages follow from these diagnostics.


The frozen ETF campaign designates six SPY/QQQ session hypotheses for forward diagnostics
alongside four historical shadows. Enrollment uses immutable registration and registry
CAS during controlled deployment; restart installs the new generation before readiness
is verified. All remain unqualified, and active-alpha count remains zero. Inspect the
[results and limits](alpha-session-campaign-2026-09-17.md); positive historical marks
are not Alpaca paper-account P&L.

### Operator entry cancel

`/cancel <id>` previews one resting entry (signal id) with Cancel entry and Keep buttons;
only the button sends the single, never-retried broker DELETE. CLI: `copilot cancel <id>`
previews, `copilot cancel <id> --confirm` cancels. It works for timed and untimed entries
and uses the durable `entry_cancel` path (cause `operator`). The reply is one of:
cancelled (broker confirms no fills); filled before the cancel (position open and
protected, no halt); or unconfirmed (new risk halts, inspect exact broker fills and
protective orders; no retry). A partial fill racing the cancel therefore halts until
reviewed. Refusal tokens (nothing was cancelled, no halt):

| Token | Meaning |
| --- | --- |
| `unknown_signal` | no such signal |
| `not_resting` | filled, closed or failed already; an untapped card replies "not submitted yet", a dismissed or expired one "never entered ... nothing to cancel", an entry not yet at the broker "still being submitted; try again in a minute" |
| `cancel_in_progress` | a cancel exists for this signal (cancelling or cancelled) |
| `filled_before_cancel` | an earlier cancel found the entry filled and protected |
| `close_active` | a close is active for the symbol |
| `incomplete_or_changed_bracket_group` | broker group incomplete or changed; inspect broker orders |
| `broker_cannot_cancel` | the broker has no exact-order cancel |
| `no_durable_entry` | no durable desk entry for the broker order |
| `entry_group_unavailable:<Type>` | the broker group could not be read |

Inspect with `copilot db queue --kind entry_cancel`.

### Auto-entry (paper)

Contract and measurement: [paper auto-entry](paper-auto-entry.md). `execution.auto_entry: paper` is active only
on Alpaca paper with `execution.native_entry_lifetime: session`; a live account, or `native_entry_lifetime:
off`, refuses to start with it set, and the simulator leaves it inactive. In YAML write the off value quoted,
`auto_entry: "off"`: a bare `off` parses as a boolean and fails validation. `/status` and
`scripts/verify_runtime.py` show the setting and whether it is active.

- **Only LLM-approved cards.** A native card is marked for auto-entry only when the LLM gate approved it (its
  `llm_verdict` applied, `approved: true`, no `error`). A daemon started with `copilot service daemon --no-llm`
  records deterministic approvals with no verdict, so its suggestion cards are ordinary tap cards (Execute and
  Dismiss, no auto line) and the sweep enters none; an LLM error withholds the native card altogether
  ([LLM gate outage](#llm-gate-outage)).
- **Catalog cards.** `execution.auto_entry_catalog` (shipped `["pead", "insider_watch"]`, operator approval
  2026-11-14) also marks an enabled PEAD-probe or insider-watch card of a scheduled suggestion scan, with no LLM
  approval and the lifetime of its `alpha_policy`; admission, `probe_block_reason` and the frozen-contract check
  still apply, and the watch card line reads "auto-entered on paper; unvalidated; earns no promotion credit".
  Remove an id (or set `[]`) and do the [controlled restart](#controlled-maintenance-and-restart) to stop new
  markers for that source. That does not stop a card already marked that day: while `auto_entry` stays on, the
  sweep still enters it if the restart lands inside its `execution.card_freshness.fresh_seconds` (1,800 s)
  window. To stop it, set `auto_entry: "off"` ([turn it off](#auto-entry-paper)) or `/cancel` the entry. The list
  is inert, with an `auto_entry_catalog_inert` warning at load and "Auto-entry: off (catalog list inert)" in
  `/status`, whenever `auto_entry` is `"off"`. `portfolio.max_non_native_positions` (shipped 5 of the 8 slots, `null` removes it) refuses a catalog,
  probe or alpha entry with `non_native_capacity` once open plus in-flight non-native positions reach it: a
  business refusal, not a halt, so look for that reason before suspecting the broker when a catalog card is not
  entered.
- **Turn it off.** Set `execution.auto_entry: "off"` (quoted) in `config/config.yaml` and do the
  [controlled restart](#controlled-maintenance-and-restart). Leave `auto_entry_catalog` as it is: with the
  switch off the list is inert (`auto_entry_marker` marks nothing), `load_config` logs one
  `auto_entry_catalog_inert` warning and the daemon starts normally. A live-account deploy sets the same
  `auto_entry: "off"`. There is no runtime command; `/panic` halts all
  new risk at once, and `/resume` follows the usual rules. Cards recorded while it was on keep their marker;
  after the restart the sweep and digest jobs are not registered, so a marked card still `PENDING` is not
  entered: it keeps its Dismiss-only card and expires with the session.
- **Card states.** A new native card says "Paper auto-entry: entered for you on the paper account; no tap
  needed" (it carries no separate session-close bullet: that line says it) with **Dismiss** until the entry is
  placed, then **Cancel entry...** (its callback opens the `/cancel` preview with Cancel entry and Keep). The
  line shows only while the card is `PENDING`, `SUBMITTING` or `EXECUTED`; a card delivered in any other status
  renders exactly as a tap card. Not every refusal gets a fresh card:
  - still `PENDING` (risk or admission refused, or the sweep ran more than
    `execution.card_freshness.fresh_seconds`, 1,800 s, after the card): a fresh card says "Auto-entry refused:
    {reason}" or "was not placed in time" and carries the normal Execute and Dismiss;
  - expired, missed or re-priced at the sweep's tap check: the card's buttons are struck (Re-evaluate for a
    configured contract) and one notice says "Auto-entry #id SYMBOL not placed: {reason}." (a re-price says
    "re-priced; review card #new_id", the replacement being an ordinary tap card);
  - `FAILED` (rejected at submission): the existing `entry/{work_id}/rejected` notice.
- **Vetoes.** Dismiss before placement; Cancel entry... or `/cancel <id>` while the entry rests (one DELETE,
  never retried; a fill racing it halts new risk until reviewed). The session-bounded lifetime cancels an
  unfilled entry at the submission session's close + 5 minutes. The Dismiss-before-placement window is short,
  from seconds up to about one minute, because the sweep runs right after the scan and every minute, so most
  vetoes will be cancels of resting entries.
- **Messages.** Each filled auto entry sends one `Auto-entry #id SYMBOL filled ...` notice. Three routine
  notices are folded into the **digest** at the regular close + 15 minutes (16:15 New York, earlier on an
  early close): the `accepted` resolution, the deadline cancel intent and the deadline cancel result confirmed
  unfilled. A routine notice the digest can no longer report is queued as usual: once the digest of the entry's
  New York date is queued, or for an entry of an earlier date. Never folded: anything resolving an `UNKNOWN`
  outcome, operator cancels, `entry-terminal` (a broker-side end), refusals, ratchets, exits, partial fills,
  missed bounds and halts.
- **Where to look.** The `card/{signal_id}` stream's `auto_entry_attempted` event (outcome, reason,
  signal and work status, `expiry_kind` `expired` or `repriced` for a card the sweep's tap check expired; a
  synchronous rejection reads `rejected at submission`);
  `copilot db queue --kind entry`; `copilot cards outcomes` for `entry_trigger`, `operator_action` and the
  `operator` block ([card evidence](card-evidence.md#operator-outcomes)). The 20-session pass criteria are in
  the [auto-entry doc](paper-auto-entry.md#measurement).

### Weekly scorecard

One Telegram `MESSAGE` per ISO week answers "is anything working?" for the three lanes (native cards, the PEAD
probe, insider watch): last week's cards sent, entries (auto and tap), fills, closes and realized R, the
trailing 90 days' realized and counterfactual records, and the account's adjusted equity at both ends of the week
([contract](card-evidence.md#weekly-scorecard)). Configuration is the `scorecard:` block (`enabled`, code default
`true`; `due_weekday` 5 = Saturday; `due_time_et` `"09:00"`; `activity_days` 7; `record_days` 90).

- **Preview.** `copilot cards scorecard [--days 7]` prints the same text and sends nothing. It reads the journal
  and the ledger and fetches paced SIP bars through the delayed reader, so run it outside a scan window.
- **Key and due time.** The daemon's `weekly_scorecard` job ticks every 15 minutes and at startup. The key is
  `weekly-scorecard/{iso_year}-W{iso_week:02d}` (a `weekly_scorecard` event on stream `scorecard/weekly` shares the
  transaction with the message), so a second tick or a restart queues nothing. It is due from Saturday 09:00 New
  York time and a daemon that was down then publishes the missed week on its first tick up to 4 days after the
  due (with the shipped Saturday due, through Wednesday 09:00 ET); a start after that sends nothing for the missed
  week, and the next Saturday publishes the next week.
  Quiet hours do not apply: it is not an incident notice.
- **Failure and retry.** A running scan defers it. Any failure logs one `weekly_scorecard_failed` line with the
  exception's type name only and the next 15-minute tick retries, until the catch-up window closes; nothing
  raises into the scheduler and nothing halts. A lane whose counterfactual bars could not be read says so with a
  type name and shows `n/a`; the rest of the message still goes out.
- **Disable.** Set `scorecard.enabled: false` and do the [controlled restart](#controlled-maintenance-and-restart);
  the job is then not registered. There is no runtime command.
- **Reading it.** Descriptive only: nothing in `risk/`, admission or `card_policy` reads it. Its footer says that
  counterfactual labels assume study-price fills and that no lane has validated edge.

### Timed alpha lifecycle operations

Explicitly timed alpha positions and new native entries (marker `decision_provenance["entry_lifetime"]`, `execution.native_entry_lifetime: session`) participate in [trade lifetimes](alpha-trade-lifetimes.md); historical positions receive no inferred limits. A cancel whose DELETE the broker refused (the call errored, e.g. 422 not cancelable) and that then finds the entry fully filled with protective exits intact by exact read resolves as `filled_before_cancel` without a halt; an accepted DELETE followed by a fill is `unknown` and halts. Resting deadlines request one exact entry cancellation, then reconcile by GET. `entry_cancellation` readiness and `trader_entry_cancellations_unresolved` expose unresolved work. Entry admission remains blocked during cancellation even before an uncertainty halt. A working partial fill of a native, PEAD-probe or insider-watch entry rests until its submission session's close + 5 minutes and is reviewed only if it is still part-filled then. A catalog entry never rests past its own resting deadline and is reviewed at once without a configured calendar; a native entry without a calendar keeps its 16 h outer bound. `/resume` is refused while any entry is part-filled ("Unconfirmed broker entry … remains"). Terminal or alpha partials, replacements and ambiguous outcomes require protection review at once and retain journal/outbox evidence; never manually replay the DELETE. A halt reason `partial_entry_requires_protection_review` whose parent order later reads fully filled with its exits live (target `new`, stop `held`) is stale; clear it with `/resume`. `/resume` rechecks unresolved cancellation and timed-position evidence.

A failed evidence read of a timed position (its durable entry identity, the broker order-group read, the session calendar or, at a passed holding deadline, the broker clock) is retried by each reconciliation pass (the 60 s monitor, plus one per stream trade update and non-dry scan) and is not a halt by itself: `execution.lifetime_evidence_review_after_failures` (default 5, range 1-60; `1` halts on the first counted failure) consecutive failed passes of one signal are required (about 5 minutes when only the monitor runs), counted in memory per run. Every failed pass marks `reconciliation` readiness not ready with `trade_lifetimes:{ExceptionType}` (type names only), so a persistent failure shows as degraded reconciliation and a `doctor --monitor` incident, then as a `lifecycle_evidence_unavailable:{ExceptionType}` review halt. Only the evidence read is retried: deterministic findings (a `REVIEW` decision, missing durable identity, partial exit), any failure after the evidence was read (decision, cancel or close action) and a malformed lifetime policy still halt on the first pass. A failed pass does not count while the entry is fully filled per the journaled order projection and the regular session is certainly closed per the static exchange calendar (weekend, holiday or outside 09:30-16:00 New York; early closes read as open): the count holds at its prior value and readiness still degrades. A resting entry, or any doubt in that check, counts as above. Recovery: fix the cause, confirm reads succeed (`copilot doctor --readiness`), then `/resume`. Incident 2026-10-26: a host wake-up `ConnectionError` on one read halted trading and skipped two sessions of scans. Incident 2026-11-07: an Alpaca `ReadTimeout` outage on a Saturday morning halted trading through the BLK probe.

Holding expiry waits for a current eligible broker session and uses the existing close service with a stable ID. A failed attempt is retained for operator review, not retried every monitor cycle. General close claims/results now also create durable journal/outbox notifications; confirmed financial accounting remains separate. Monitor cadence and host availability bound response time: an elapsed lifetime is not a guaranteed fill time. Session-alpha promotion remains disabled.

Inspect durable cancellation evidence with `copilot db queue --kind entry_cancel` and `copilot db events --stream entry-cancel/COMMAND_ID`. These are read-only; unresolved intents have no resend operation. An `unknown` cancel has no resolve command, but `recover()` re-reads it by exact lookup every monitor cycle (never resending the DELETE):

1. Inspect the exact parent and both legs (`copilot db queue --kind entry_cancel`, the Alpaca dashboard).
2. If the entry is still resting, cancel it manually in the Alpaca dashboard (the whole bracket). The next cycle reads the complete zero-fill group and resolves the item to `accepted` (signal `FAILED`, reservation released).
3. If it filled cleanly with both exits protecting it and the original DELETE was refused (the item's `transport_error` is set), the next cycle resolves it to `rejected` (`filled_before_cancel`); after an accepted DELETE a fill stays `unknown` and keeps blocking `/resume` (a resolve command is a follow-up), so confirm the position's protection by hand.
4. Once the item is `accepted` or `rejected`, only the halt remains: `/resume` (it rechecks unresolved cancellations first).

The [continuous timed ETF campaign](alpha-continuous-campaign.md) pairs the new lifetime contract with actual-data discovery: 48 frozen comparisons and a new trend/pullback hypothesis. Replay supports one continuous year with bounded acquisition chunks; trial/holdout accounting and session activation gates remain intact. Report research yield separately from deployment readiness.

The [completed continuous study](alpha-continuous-campaign-2026-09-17.md)
retains 36 complete runs and 12 SPY coverage failures. QQQ momentum has 415 closes
and positive primary-cost returns, but fails cost stress; zero alphas promoted.
The sector-panel path adds explicit [Rank IC/ICIR contracts](alpha-information-coefficient.md).
Existing miner ICIR is overlapping, single-symbol and unannualized.

`copilot alpha panel-study PROTOCOL --output NEW_PRIVATE_DIRECTORY` runs the
[frozen sector-panel research path](alpha-sector-panel.md): observed-calendar
native daily inputs, causal relative features, cross-sectional IC/HAC and five-session
basket/cost diagnostics. All 32 declared comparisons and every member's inspected
interval are journaled before provider access. It sends no orders or notifications,
grants no qualification/registry credit and leaves weekly mining unchanged.

The [completed sector-panel study](alpha-sector-panel-2026-09-17.md) retains
32/32 complete comparisons and zero passes. Volatility-scaled momentum has mean
Rank IC 0.0136 and +3.63% at 1 bp per side, but −4.27% at 5 bp and concentrated
gains. All formulas remain research-only; active alphas remain zero. The [persistent-book follow-up](alpha-persistent-book-2026-09-17.md) is also complete;
use the [current roadmap](alpha-roadmap.md#source-calibration-and-individual-equities--current-ordered-priorities) for next work. [Automatic Alpaca bar evidence](market-data-evidence.md) now retains raw pages and normalization outcomes.

### PEAD catalog paper probe runbook

The [live PEAD catalog probe](apriori-alphas.md#part-2-live-paper-probe) trades
only when explicitly enrolled; a completed a priori study never activates it by
itself.

- **Enrol** (once, after a leg passes its study): `copilot alpha apriori-probe
  config/research/apriori/pead-v2.json --study STUDY_DIR --leg long --generation
  N`, where `N` is the observed registry generation (`alpha status`/`alpha
  export`). There is no interactive confirmation prompt (neither `alpha probe`
  nor `alpha apriori-probe` asks): the explicit command and the observed
  `--generation` are the operator's confirmation. The command validates the study
  directory against the exact entry file before enrolling `pead_long`, and prints
  a warning when the entry's decision time (10:35) is not one of
  `scheduler.suggestion_scan_times_et` — an enrolled probe then never scans.
- **Renew** a current, unkilled probe before its term expires: the same command
  plus `--renew` (optionally `--days N`; defaults to `alpha_pipeline.probe_term_days`).
- **Demote** (retire the probe without any position action): `copilot alpha
  demote VERSION_ID --generation N`. Demoting never closes or modifies an open
  position; existing protection is retained.
- **Verify** enrolment took effect: `/alphas` shows `pead_long (any liquid
  reporter)` once enrolled and live (`probe_block_reason` clear). `copilot alpha
  status` and `copilot alpha export` show the same registry.
- **Read the evidence**: `copilot alpha status` or Telegram `/alphas` for the
  probe's term and forward record (`kind == "apriori"`; `alpha forward` covers the
  DSL alphas' forward observations, not this probe); `copilot cards outcomes` for
  the fuller measurement report — journaled `pead_decision` events, carded/
  executed/closed counts (`executed` is the number of probe signals with a
  broker fill; the report does not compute a tap rate or fill rate), realized
  mean R over closed probe trades, and the study's own counterfactual label over
  every mature event the scan saw. Neither report sends orders or notifications.
- Effective next scan after enrolment/renewal/demotion, exactly like the DSL
  registry's promote/shadow/demote. Confirm a `pead_decision` journal event
  (`ok`, `unavailable` or empty) at the next scheduled 10:35 New York scan, and,
  if an event qualified, the drift card in Telegram.
- A PEAD decision fetches each qualifying symbol's daily bars; a failed fetch is retried once after 2 seconds,
  and a second failure leaves the reason with the suffix ` (after 1 retry)`.

#### PEAD bars incident, 2026-11-05 to 2026-11-09

The PEAD decision was `unavailable` on 11-05, 11-06 and 11-09. 11-05 and 11-06
were each a single-chunk `ReadTimeout`, before #141's retry existed (merged
2026-11-06 11:29 ET, after that day's 10:35 decision), so there was no retry on
11-06. 11-09 was a sequential overrun with no error: the adjusted and raw reads
ran one after the other, each a sequential loop over 100-symbol chunks (about 14
requests of 4-8 s), past the 60 s `DRIFT_PREPARE_TIMEOUT_SECONDS`, and it also
cost the insider-watch decision that followed it in the same window.

The fix: `pead_live` chunks itself and runs all chunks of both requests
concurrently (8 at a time) on a dedicated 8-thread executor, retrying only the
failed chunk once; catalog sources now prepare concurrently under one 60 s
window. The journaled reason carries the exception type name only, never the
provider message. A cancelled chunk's in-flight GET finishes in the background
on the PEAD executor (read-only, harmless), never on the loop's shared default
executor.

### Insider watch Form 4 capture

The [watch cards](apriori-alphas.md#watch-cards) read SEC Form 4 filings from a daemon worker
(`agentic_trader/data/insider_capture.py`), enabled with `insider_watch.enabled`.

- **Schedule.** After 06:00 New York, one pass per day; a pass that cannot finish retries every 30 minutes. It
  yields to the suggestion-scan windows (`scan_window`), which are never delayed. It captures each missing
  filing date in order, yesterday at the latest, starting from `insider_watch.backfill_from` (2026-10-01) on
  the first run and from the last journaled date afterwards. A weekend or federal holiday is journaled
  `no_index` without a request; a business-day index that is a 404 is held, requested once more when a later
  index returns, and then recorded `no_index` (`closed_inferred`). A date is journaled once every one of its
  cohort-v3 Form 4 documents was read. A document that does not parse (its exception type name) or exceeds
  the 16 MiB body budget (`document_too_large`) is recorded as that document's `error` at once. A document
  404 may be EDGAR still publishing it: the first one holds the date (nothing recorded, `pending`; the time is
  kept in the worker's memory, so a restart starts over), and only a 404 again on a pass at least 30 minutes
  later records `document_not_found`; a 200 meanwhile captures it normally. A recorded error leaves the date
  journaled, and the issuer's symbols are blocked from watch cards while that date is inside the cluster
  window plus cooldown. A transport error (after one retry), a 429 or a 5xx records nothing for the date,
  which the next pass retries.
- **First deploy.** The first backfill from 2026-10-01 is about 1,900 SEC requests (about 16 minutes at 2 per
  second). Deploy before about 10:00 New York or after the 10:35 decision, so it finishes outside the scan
  window it yields to. `insider_capture` readiness is not ready until that first pass finishes, and a 10:35
  decision before then is `capture_not_current`. With no capture yet it reads ready (`not_due; no capture yet`)
  only until a pass has run in this process: once a pass has run and captured nothing, it stays not ready
  until a capture exists, through later waiting and scan-window polls.
- **Credential.** `EDGAR_USER_AGENT` (an identifying contact string, required by SEC) is read from the daemon's
  environment only and sent as the `User-Agent`. Never print, log, journal or commit it; failures are logged by
  exception type name. Without it the worker idles (`missing_user_agent`, logged once) and `insider_capture` reports not ready.
- **Journal and files.** One `insider/form4/<filing date>` event per date on journal stream `insider/form4`
  (transactions, index and row counts, per-rule drops, one record per document). Raw bytes are private files
  under `<state>/data/insider/<filing date>/`, never in Git.
- **Readiness.** `insider_capture` is ready while the latest captured filing date is at most 4 days old (a long
  weekend); it is not a data-quality check. Inspect with `uv run copilot doctor --readiness` and the journal
  stream. Parse errors of the trailing 30 days are appended to the detail.
- **Decision journal.** The 10:35 scan journals one `insider_watch_decision` per session on `scan/<ET date>`
  (`completed`, `skipped` or `unavailable`, its reason, counts, phase timings). A session without a card is
  normal when no cluster qualifies (`completed`, zero events).
- **Unavailable reasons.** An unavailable decision sends no card and queues one
  `insider-watch-unavailable/<date>` notice; native and PEAD cards are unaffected.

  | Reason | Meaning and action |
  | --- | --- |
  | `capture_not_current: latest filing date X` | The capture is behind D minus 1 day. Check `EDGAR_USER_AGENT`, the `insider/form4` stream and EDGAR reachability; the worker catches up on its next pass. |
  | `scope_mismatch: <date>` | The capture of that date was taken under another scope (cohort CIKs or owner rules) than the history reads, so the history ends before it. The worker refuses to capture over an archive that is not the pinned one (`InsiderArchiveMismatch` in `insider_capture` readiness); restore the pinned archive. Journaled captures are never rewritten: investigate before changing anything. |
  | `calendar_source` / `calendar_mismatch` | The trading calendar was not Alpaca's, or its prefix differs from the study's pinned digest. Never relax the pin; investigate the calendar source. |
  | `plausibility_cache_missing` | The pooled cube's raw-bar cache (`insider_watch.pooled_cache_dir`) is not on this machine. Restore the cache; there is no silent pass. |
  | `plausibility_not_checked` | Defensive: the archive was read without the study's plausibility bars. The daemon always builds the reader, so this is not expected; there is no silent pass. |
  | `timeout` | The preparation outlasted the scan's shared 60 s bound: a cold archive read near 10:35 (the read continues; the next decision finds it done). Sources prepare concurrently, so one slow source cannot use up another's time. Check the phase timings in the journal. |
  | `error: <Type>` | The preparation raised (for example a cube or digest mismatch, or a history seeded under another entry). The type name is in the reason; the daemon log has the traceback. |
  | `not_a_trading_session` | The scan ran outside a regular session; no action. |
  | `service unavailable: <Type>` / `insider watch source unavailable` | The frozen entry, its protocol or a client could not be built. The exception's type name (only) is in the reason; fix the config or digest and restart. |

  A `skipped` decision (halt, gated session or late scan) is not a fault. Lateness uses
  `apriori.max_drift_lateness_seconds`, the same cap as the PEAD probe: changing it moves both.
- **Operate.** Use `copilot cards outcomes` for the evidence block. To stop new watch cards without touching
  positions, set `insider_watch.enabled: false` and restart; open watch positions keep their protection.

### Earnings calendar capture

A daemon worker (`agentic_trader/data/earnings_capture.py`), enabled with `earnings_capture.enabled` (shipped
`true`), keeps a dated record of the Nasdaq forward earnings calendar, so that each season's forward dates are
kept as they were published. The [release exit](#release-exit) reads the latest capture
(`EarningsCaptureStore.reports_between`) beside the live Nasdaq lookup; with the capture off or stale, a failed
live lookup leaves a position `unknown` (never closed), so turning the capture off makes `unknown` more likely.
The capture is also the earnings blackout's fallback: when the live lookup raises or cannot verify, the scan and the
tap gate read the same store (`resolve_earnings`) and apply the blackout from the capture; with neither source,
`risk.earnings_calendar_unknown: closed` (shipped) refuses equity entries
([risk policy](risk-policy.md)).

- **Schedule.** On each New York weekday after 06:00, outside the suggestion-scan windows (which are never
  delayed), it takes one capture dated that day. A poll runs every 30 minutes until one is journaled.
- **Targets.** One Nasdaq calendar page per weekday from today through `earnings_capture.horizon_days` (28)
  ahead, one request per second. A page is accepted only with HTTP 200, `status.rCode` 200 and a `data` object (a
  soft-error page with `data: null` is unaccepted, never an empty day). A page is retried once, only after a
  transport error, HTTP 429 or a 5xx; any other unaccepted response fails the pass at once.
- **All or nothing.** If any page is still unaccepted (after its retry, where one applies), nothing is journaled and the next poll
  tries again. A scan window that opens between two requests stops the pass quietly.
- **Journal and files.** One `earnings/calendar/<capture date>` event on stream `earnings/calendar` holds every
  forward row and each page's body digest. The compressed raw bodies are private files under
  `<state>/data/earnings_calendar/<capture date>/`, never in Git.
- **Readiness.** `earnings_capture` is ready while the latest capture is at most 4 days old (a long weekend).
  A failed poll is observed by exception type name and stays ready while a capture that recent exists, so a
  transient Nasdaq outage does not page; the component turns not ready once the latest capture is older than 4
  days or the worker stops observing. With no capture yet it reads ready (`not_due; no capture yet`) only until
  a pass has run in this process. It is not a data-quality check.
- **Runbook.** Inspect with `uv run copilot doctor --readiness` and
  `uv run copilot db events --stream earnings/calendar --limit 1`. A not-ready component means no capture in
  4 days: check Nasdaq reachability and the daemon log (`earnings_capture_failed`: for an incomplete capture the log names the
  target date and the reason, an HTTP status, `rCode`, fixed string or exception type name; for any other failure the
  exception type only). A missed day cannot be recovered afterwards, because a later fetch shows the calendar as
  revised since, not as it was published that day. To
  stop the worker, set `earnings_capture.enabled: false` and restart (the release exit then has the live lookup
  only).

When `earnings_capture` readiness is not ready while Nasdaq is failing, equity entries are being refused (policy
`closed`). The config-only rollback is `risk.earnings_calendar_unknown: open` plus a controlled restart. A
`scan --dry-run` uses a temporary journal with no capture, so during a Nasdaq outage under `closed` it refuses
equities that the daemon clears from its capture.

#### Incident: Nasdaq 403, 2026-11-10 to 2026-11-12

Nasdaq's CDN returned HTTP 403 to the desk's Python clients from about
10:38 ET on 11-10 to about 07:50 ET on 11-12 (about 45 h). `pead_decision` was unavailable on 11-10 and 11-11, the
11-11 capture failed (`CaptureIncomplete`), and the equity earnings blackout failed open throughout (no blackout,
"Unverified" note), so a native card could have been auto-entered days before a report. The fallback and the
`closed` policy above close that gap; the live client and its headers are unchanged. A 2026-11-13 follow-up
made an HTTP 200 soft-error page (`status.rCode` other than 200, or `data: null`) unverified in the live lookup,
so the blackout reads the capture instead of treating it as "no reports".

### Filings capture

A daemon worker (`agentic_trader/data/filings_capture.py`), enabled with `filing_veto.capture` (code default
`false`), journals each covered symbol's recent negative EDGAR filings as the evidence of the `filing_veto` entry
rule ([spec](superpowers/specs/2026-11-06-release-exit-filing-veto-design.md)).

- **Symbols.** The corporate-actions worker's list, read on each pass: the universe, held equities (tracked and
  broker-held) and `corporate_actions.extra_symbols`. Dynamic-universe names (up to 20 per scan) are not on it,
  so in v1 they are uncovered by design: their candidates journal `uncovered` and are never refused, and the
  `filing_veto` block of `cards outcomes` reports them apart (`by_universe.dynamic`) from the static names.
- **Schedule.** On each New York weekday, one pass per slot: `open` at the first poll from 06:00, and
  `pre-HHMM` `filing_veto.pre_scan_minutes` (30) before each suggestion scan (with 10:35 and 14:35: `pre-1005`
  and `pre-1405`). The worker polls every 5 minutes and runs only the latest due slot, so a slot missed while
  the daemon was down is skipped once a later one is due. It never runs inside a suggestion-scan window (which
  is never delayed): a window that opens between two requests stops the pass and journals nothing, and the
  slot runs after the window.
- **Requests.** The SEC ticker map (`www.sec.gov/files/company_tickers.json`) once per pass, then each mapped
  CIK's `data.sec.gov/submissions/CIK##########.json` (only `filings.recent` is read; symbols sharing a CIK
  share its request). Two requests per second; one retry after 5 seconds, only after a transport error, HTTP
  429 or a 5xx; only those two hosts, no redirects, the 16 MiB body budget and a 120 s deadline per request.
- **Outcomes.** Each requested symbol is `covered`, `unmapped` (absent from the ticker map, or under two CIKs:
  never guessed) or `failed` (`http_<status>` or the exception type name). A failed ticker map, or five CIKs
  failing in a row (`consecutive_failures`: an EDGAR outage rather than a few bad symbols; a success resets the
  count), fails the whole pass: nothing is journaled and the next poll retries the slot.
- **Journal.** One `filings/capture/<ET date>/<slot>` event on stream `filings/capture` per pass: `requested`,
  `covered`, `unmapped`, `failed`, `ticker_map_sha256`, `fetched_at`, `lookback_days` and `filings`. A covered
  symbol's list holds its `NT 10-K`/`NT 10-Q`/`NT 20-F` (and `/A`), adverse 8-K (Items 2.04, 2.05, 2.06, 4.02,
  5.01) and `424B4`/`424B5` filings dated within the widest window (60 days); an empty list is the evidence of
  no such filing. Each filing carries its `primary_document` and `primary_doc_description` (EDGAR's
  `primaryDocument` and `primaryDocDescription`; null when absent), so an offering match can be read as debt or
  equity: `424B4`/`424B5` cover equity, convertible and debt offerings alike, and the cited negative drift is
  for convertibles. Raw bodies are not kept.
- **Credential.** `EDGAR_USER_AGENT`, as for the insider capture: read from the daemon's environment only, sent as
  the `User-Agent`, never printed, logged, journaled or committed. Without it the worker sends nothing and
  `filings_capture` reports `missing_user_agent` (not ready).
- **Readiness.** `filings_capture` is ready while the newest pass that covered at least one symbol and at least
  90% of its mapped (requested minus unmapped) symbols is at most `filing_veto.max_age_seconds` (4 days) old.
  The detail counts the newest pass's covered, unmapped and failed symbols, failures by status or type name,
  and names the last 90% pass when the newest one fell short. A failed poll is observed by type name and stays ready while such
  a pass exists. With no pass yet it reads ready (`not_due; no capture yet`) only until a poll has passed the
  weekend, scan-window and 06:00 gates in this process. It is an ordinary component under quiet hours. It is
  not a data-quality check of EDGAR itself.
- **Runbook.** Inspect with `uv run copilot doctor --readiness` and
  `uv run copilot db events --stream filings/capture --limit 1`. `low coverage` means many mapped symbols
  failed: read the failure breakdown in the detail and the daemon log (`filings_capture_failed`, with the
  pass's reason in `detail`: the ticker map's status or type name, or `consecutive_failures`); `http_403`
  usually means SEC rejected the user agent, `http_429` throttling. `stale` means no recent pass at all: check
  `EDGAR_USER_AGENT` and SEC reachability. Evidence that is stale,
  missing or does not cover a symbol never refuses an entry. To stop the worker, set `filing_veto.capture:
  false` and restart.
- **Before enforce (record).** The filing veto and the release exit shipped in `preview` on 2026-11-07 and `enforce` on 2026-11-16, on the [preview-week evidence](filing-veto-release-exit-preview-2026-11-14.md). The list below is the record of what was open (the same list is in the [release exit](#release-exit) section):
  1. Open (v1 gap): dynamic-universe names are uncovered by the filings capture by design; they journal
     `uncovered` and are never refused (their rate is reported apart, `by_universe.dynamic` of the `filing_veto`
     block).
  2. Done: `offering` is journal-only. `filing_veto.enforce_categories` (shipped `late_filing`, `adverse_8k`)
     names the categories that refuse under `enforce`; an offering match is still journaled and labelled
     (`🗂 Filing (not enforced)`).
  3. Done: catalog (`pead`, `insider_watch`), paper-probe and alpha-versioned cards are exempt from the filing veto
     at both gates (the release exit's scope); their `filings` block records `exempt: true`.
  4. Done: the morning operations summary lists the release exit's gaps (a missing pass, `unknown` native
     positions, owed closes never notified, owed closes never attempted; see the release exit's Failure and
     Notice bound items).

### Release exit

The release exit (`agentic_trader/execution/release_exit.py`, `release_exit.mode`, code default `off`) keeps a
native equity position from being held through an earnings release
([spec](superpowers/specs/2026-11-06-release-exit-filing-veto-design.md), section 3). It changes no entry rule,
never touches the trading halt and opens no lifetime review.

- **When.** A five-minute daemon job (`release_exit`) runs one pass per New York trading day, on its first tick
  at or after the close minus `release_exit.minutes_before_close` (30, valid 10–120): 15:30, or 12:30 on a 13:00
  early close. The close and the next session come from the lifetime service's
  broker calendar. A daemon started after that day's close skips the date and journals nothing for it. The job is
  registered unless the mode is `off` or the desk has no broker trading calendar (no Alpaca credentials, as in a
  simulator without keys); without one the daemon logs `release_exit_disabled` once at startup and runs no pass.
- **Which reports.** With T today and N the next trading day: a report on T after the close or at an unspecified
  time, any report dated after T and before N (a weekend or holiday), or a report on N before the open or at an
  unspecified time. A report on N after the close is N's own pass.
- **Evidence.** The union of the live Nasdaq lookup (the earnings blackout's calendar and cache, over T to N) and
  the latest [earnings calendar capture](#earnings-calendar-capture) when it is at most 4 days old and holds every
  weekday of T to N (a malformed capture payload reads as unusable and is logged as `earnings_capture_unreadable`). A report in either source counts; on a timing disagreement the reading that exits today wins.
  `none` needs a verified live lookup or a usable capture; with neither the status is `unknown`, which is never
  closed and never read as "no report".
- **Scope.** Tracked `EXECUTED` equity positions, both directions. A catalog card (`pead`, `insider_watch`), a
  paper probe (`probe`) or an alpha-versioned card (`alpha`) is journaled `exempt` with its decision and never
  closed; non-equity positions are skipped.
- **Journal.** One `release_exit_pass` event per date (stream `release-exit`, key `release-exit/<ET date>`):
  `mode`, `trading_day`, `next_trading_day`, `close_at`, `capture_date` and one entry per position (`signal_id`,
  `symbol`, `direction`, `scope`, `status` (`would_close`, `close`, `none`, `unknown` or `exempt`), `decision`,
  `report_date`, `timing`, `sources`, `live_verified`, and `request_id` for a `close`).
- **Preview.** Each `would_close` position gets one notice in the pass's transaction (key
  `release-exit/<ET date>/<signal id>/<report date>`, so a report that qualifies on two passes, such as one on the
  next session at an unspecified time, is noticed on each): "Release exit (preview): SYMBOL reports DATE before
  open. In enforce the desk would close this long at about 15:30 ET today. Nothing was sent to the broker;
  /close SIGNAL_ID closes it manually." It names `/close` with the position's signal ID, the single-position
  close: `/flatten` would close every broker position, the exempt PEAD, probe and insider-watch ones included. It
  is an ordinary outbox message sent during market hours.
- **Enforce.** After the pass is journaled, each `close` entry goes once through `PositionCloseService.close_signal`
  with request ID `release-` plus the first 32 hex digits of
  `sha256("native/<signal id>/<report date>/<ET date>")` (stable across ticks and restarts within the trading day,
  new on the next day's pass, so a close that failed on one pass never blocks the next) and context
  `{reason: release_exit, report_date, timing, sources}`; the close service keeps its intent, recovery and refusals.
  Each close holds the desk's reconciliation lock (as the monitor, `/close` and `/flatten` do) for its own call and
  journaled result only, never across the pass, so the earnings lookups never stall the position monitor.
  Each result is a `release_exit_close` event (key `release-exit/<ET date>/<signal id>`: `close_result`,
  `close_status`, `outcome` `submitted`, `refused`, `failed`, `error` or `already_exiting`, `notified`). A refused, failed or
  raising close queues "Release exit could not close SYMBOL: reason." (key
  `release-exit/<ET date>/<signal id>/<report date>/failed`) with "The position keeps its stop; /close SIGNAL_ID
  closes it manually." when the request never reached the broker, or "Check its protective orders at the broker;
  /close SIGNAL_ID closes it manually." once it did (the reason then carries the broker's protection statement). A
  position that is already closed, or that another close or exit order owns, gets no notice. Nothing is retried:
  a restart re-calls only a close whose result was never journaled, and the stable request ID makes that call a
  no-op. Only a process whose configured mode is `enforce` makes those calls: a daemon restarted into `preview`
  after an interrupted `enforce` pass never touches the broker.
- **Failure.** A pass that raises before journaling is retried on the next tick until the close. If this process
  attempted the date's pass and it never completed, its first tick at or after the close queues one
  `release-exit-unavailable/<ET date>` notice naming the exception type only. Two cases queue **no** notice and
  show only as a date missing from the `release_exit` block of `cards outcomes` (and as `release_exit_failed` in
  the daemon log): the broker calendar unavailable through the close (the close time is then unknown), and a
  host asleep, or a daemon down or restarted, through the whole window from close − `minutes_before_close` to
  the close. Both are reported by the next morning's operations summary as a missing `release-exit/<ET date>`
  pass ([operational monitoring](operational-monitoring.md)). Readiness is unchanged.
- **Notice bound.** Notices are queued only up to the trading day's close + 30 minutes (16:30, the end of the
  alert window; 13:30 on an early close). A failed owed close, or an unavailable date, found later is journaled
  (`notified: false` on the `release_exit_close` event) and logged (`release_exit_close_not_submitted`,
  `release_exit_unavailable`), never sent as a live notice. The next morning's operations summary lists each
  such refused, failed or errored close (symbol, signal ID, `/close SIGNAL_ID`; a `submitted` or `already_exiting`
  close owes no notice), every native position whose status was `unknown`, every owed close with no close event
  at all (the process died or the host slept between the pass and its closes, and was not restarted that day),
  and a missing pass, for the trading day that ended the quiet period.
- **Runbook.** Inspect with `uv run copilot db events --stream release-exit --limit 5` and the `release_exit`
  block of `uv run copilot cards outcomes` ([card evidence](card-evidence.md#release-exit)). The daemon log
  carries `release_exit_failed`, `release_exit_lookup_failed`, `release_exit_unavailable` and
  `release_exit_close_not_submitted` with type names or fixed outcomes. To act on a preview notice,
  `/close SIGNAL_ID` (the notice names it) closes that one position; `/flatten` would close every broker position,
  exempt ones included. To stop the job, set `release_exit.mode: off` and restart. The shipped config is
  `enforce` since 2026-11-16 (decision and evidence: [preview week](filing-veto-release-exit-preview-2026-11-14.md));
  rollback to notices only is `release_exit.mode: preview` plus a controlled restart. The veto's rollback is
  `filing_veto.entry_block: preview`, or adding `offering` to `filing_veto.enforce_categories` to widen it.
- **Before enforce (record).** The release exit and the filing veto shipped in `preview` on 2026-11-07 and `enforce` on 2026-11-16, on the [preview-week evidence](filing-veto-release-exit-preview-2026-11-14.md). The list below is the record of what was open (the same list is in the [filings capture](#filings-capture) section):
  1. Open (v1 gap): dynamic-universe names are uncovered by the filings capture by design; they journal
     `uncovered` and are never refused (their rate is reported apart, `by_universe.dynamic` of the `filing_veto`
     block).
  2. Done: `offering` is journal-only. `filing_veto.enforce_categories` (shipped `late_filing`, `adverse_8k`)
     names the categories that refuse under `enforce`; an offering match is still journaled and labelled
     (`🗂 Filing (not enforced)`).
  3. Done: catalog (`pead`, `insider_watch`), paper-probe and alpha-versioned cards are exempt from the filing veto
     at both gates (the release exit's scope); their `filings` block records `exempt: true`.
  4. Done: the morning operations summary lists the release exit's gaps (a missing pass, `unknown` native
     positions, owed closes never notified, owed closes never attempted; see the release exit's Failure and
     Notice bound items).

## Provider read and forecast hardening

See [forecast contract hardening](forecast-contract-hardening.md). Active `doctor` includes
an exact request against the scan-bar feed (under `sip_delayed`, a delayed SIP request beside a
recent one on the quote feed: [scan bars](#scan-bars-on-delayed-sip)); HTTP permission and actual
bar freshness are distinct. Read fallbacks share bounded executor capacity and Alpaca
socket timeouts. Unfinished reads are never replayed by the fallback wrapper.

## Raw bar evidence operations

The daemon and research compositions now retain [Alpaca bar evidence](market-data-evidence.md)
in the private state directory. Budget failures reject the Alpaca acquisition and
retain a failure receipt; no evidence is automatically deleted. Monitor disk growth
and back up referenced pages with research journals. Capture success, worker readiness
and recent-feed entitlement remain separate checks.

### Market-data entitlement finding

The September 17 read-only [access probes](research-data-sources.md) confirmed
recent SIP is forbidden by subscription, with 199/200 requests still available.
Delayed SIP and current IEX succeeded. Historical research can proceed; do not
backdate delayed observations or silently switch a qualified alpha's feed.

Source-specific [volume calibration](alpha-volume-calibration.md) uses the shared
daily study harness with frozen training/forward intervals and exact feed identity.
`alpha volume-study` is research-only. `/alphas` now provides a compact explanation
and status summary; use `alpha forward` and `alpha list` for full evidence/definitions.

### Scan bar source and pacing

([diagnosis](scan-bar-source-2026-12-01.md)) Alpaca limits the data API by HTTP request, and a long hourly
read is several pages, so the scan fetcher's pacer counts requests, not reads.

- **Paced per HTTP request.** The bounded Alpaca data clients take one pacer token before every GET attempt:
  each page, each SDK 429/504 retry and the connection-reset retry, at `market_data.max_requests_per_minute`
  (150, under the data API's 200). Grants are evenly spaced, 60 / limit seconds apart (0.4 s at 150), first come
  first served; the first grant after idle is immediate and idle time earns no burst credit. Mutations are never
  paced. The fetch phase of a scan takes about 6 minutes, not about 4: that is expected.
- **Read deadline.** `market_data.bar_read_deadline_seconds` (default 30, at most 120, at least
  `timeout_seconds`) is the deadline per bar read attempt. It covers pacing, pages and the SDK's 3 s
  rate-limit waits. `timeout_seconds` stays the socket timeout and the deadline of latest-price reads.
- **One source per bar read.** A bar read uses the first provider that supports the symbol and never falls back
  to yfinance: scan bars never change source silently. Futures (`/`-prefixed), indexes (`^`) and FX (`=`)
  symbols are yfinance's only source. A failed read returns an empty frame marked `bars_unavailable` and logs
  `market_data_all_failed`. `fetch_latest_price` keeps its yfinance fallback.
- **Reading the logs.** `alpaca_get_rate_limited` (WARNING, URL path and HTTP status only) is one GET that the
  SDK is about to wait 3 s on and retry. Its message names the status: 429 is a rate limit, and a cluster of them
  means the combined request rate is too high (other workers share the feed); 504 is an Alpaca gateway timeout,
  not our rate. A few per scan are noise. Trading-API GETs log it too (`/v2/orders/…`, `/v2/positions`): eight
  hit the reconciliation reads at 2026-12-01 10:10–10:11 ET, a minute after the WMT stop filled, before the
  status was logged. `scan_bars_unavailable` (WARNING, `contract`) is a contract whose
  daily or hourly read failed; it counts in `funnel.fetch_failed`, as does an evidence-capacity refusal. A
  failed dynamic name never reaches that count: its read is the dynamic block's `fetch_failed` reason (log
  `scan_bars_unavailable` too), so read `funnel.fetch_failed` together with the dynamic block's `fetch_failed`
  reasons. Both should be about 0 after a normal scan. Every candidate's `bars_feed` `1d` and `1h` should read
  `alpaca:sip`; `15m` is null when 15m bars are not fetched ([card evidence](card-evidence.md#limits)).

### Scan bars on delayed SIP

Since 2026-11-07 the shipped config sets `market_data.scan_bars: sip_delayed` (code default
`configured`): scan bars come from SIP, and every request ends `market_data.sip_delay_minutes`
(16, from 16 to 60) before now. IEX bars hid about two-thirds of the setups that the SIP-measured
evidence (the card-stats prior, the setup base rates, the bracket counterfactual) describes
([native supply](native-supply-2026-11-07.md)).

- **One definition, every reader in the same units.** `MarketDataConfig.bars_feed` and
  `bars_end_delay` serve:
  - the scan fetcher (`MarketDataFetcher`: daily, hourly (and so 4h) and 15m bars);
  - `build_bar_source` without an explicit feed (book sizing's daily batch, and the hourly labelling of
    `cards outcomes` and `card_stats`);
  - the dynamic universe's `feed` label and the `/scan SYMBOL` reference match;
  - the `card_stats` snapshot's `feed`;
  - the registry alphas' bar completeness (below);
  - the `doctor` market-data probe (below);
  - the `bars` block of every `scan_candidates_ranked` event.

  `configured` restores bars on `market_data.alpaca_feed` with no delay.
- **Why delayed.** Without the SIP subscription a SIP request ending under 15 minutes ago is HTTP 403,
  and the composite provider would then fall back to yfinance silently. The floor is 16 minutes, not 15:
  an end exactly 15 minutes old sits on the entitlement edge, where request queueing or clock skew means a
  403. `AlpacaDataProvider(end_delay=…)` clamps every bar request: a missing or later end becomes now −
  delay, an earlier end is kept, and a naive bound reads as UTC (as the SDK reads it) instead of raising.
  A window that starts at or after the clamped end sends no request and returns no bars, so `cards
  outcomes` labels a candidate decided within the delay `immature`, not `fetch_failed`. The bar evidence
  records the clamped end. A 10:35 scan still has the 9:00 hourly bar, which ended at 10:00; only its
  in-progress bar now stops at 10:19.
- **What stays real-time IEX.** Broker latest trade and quote (`alpaca_data_feed`, from
  `ALPACA_DATA_FEED`), so the tap gate re-prices on the live quote. `fetch_latest_price` keeps the
  subscription's default feed, and positions and streams are untouched. `ALPACA_DATA_FEED` still sets
  `market_data.alpaca_feed`, but under `sip_delayed` it never moves scan bars. The `alpha_pipeline`
  workers keep their own pinned feeds.
- **Liquidity reference.** The dynamic threshold is in the scan bars' units, so after the switch
  `/scan SYMBOL` ignores a cached IEX `dynamic_universe_built` reference until the next suggestion scan
  journals one on SIP.
- **Effect on cards.** A native card's entry is the latest 4h close as of about 16 minutes before the
  decision. PEAD and insider-watch catalog cards are priced from the same scan dataset's last hourly close
  (`screeners/earnings_drift.py`), so their entry is also about 16 minutes old and on SIP. The tap gate still
  re-prices on the live IEX quote, and an auto-entry's session limit order may fill a little less often
  after a rise.
- **Registry alphas.**
  - **Pinned shadow versions swap.** The registry has 16 shadow versions:
    - 12 are 15m with no clock (6 pinned `alpaca:sip`, 6 `alpaca:iex`);
    - 1 is 15m `unverified`;
    - 3 are 4h `unverified`.

    From the first SIP scan, the 6 IEX-pinned versions log `deployment_data_contract_mismatch` on every
    observation and the 6 SIP-pinned ones start accruing evidence. This is the deployment-feed identity rule
    working as designed: shadow evidence earns no promotion credit, and no qualified alpha's feed changes
    silently.
  - **The partial-bar limit and its fix.** Delayed bars hold nothing after receipt − 16 minutes, so a bar
    whose nominal close falls inside the delay is partial: at 10:35 the 10:15 15m bar has data only to
    10:19, and on an operator `/scan` before :16 past the hour so does the current 1h bar. The alpha clock
    judges completeness by nominal close, so it would count that bar complete and score the 12 clock-less
    15m shadow versions on a partial bar at every scheduled scan. Under `sip_delayed` a fixed-clock bar is
    complete only if it closes at or before receipt − `bars_end_delay`: shadow observations
    (`TradingCopilot.run_scan`) take that horizon as their `as_of`, and registry screening and probe cards
    (`FormulaicAlphaStrategy`, installed with `bars_end_delay`) cap their clock the same way. At 10:35 the
    10:00 bar (closed 10:15) is the latest complete 15m bar. The stale-bar and forecast-freshness checks
    use the same horizon, and a shadow observation's `observed_at` is that horizon. Native strategies are
    unchanged (they read the in-progress last bar, as before), and session-clock alphas read the decision
    worker's own receipt-stamped bars.
- **Research mining.** `download_bars` (`alpha mine --feed alpaca`) and `alpha replay` still default to
  `market_data.alpaca_feed`, which `ALPACA_DATA_FEED` sets (IEX in production). New Alpaca definitions mined
  that way are pinned to `alpaca:iex` and will not match scan bars. Pass `alpha replay --feed sip` with an
  `--end` before today (replay requests through the day after `--end`, capped at now), or pin SIP for the mining command (`ALPACA_DATA_FEED=sip`). `download_bars`
  sends no end and has no end delay, so the subscription can refuse such a SIP read as recent: a charged
  `bar_acquisition_failed` run, never a fallback.
- **`doctor` covers both feeds.** Under `sip_delayed` the `market_data` component runs two probes: a
  delayed SIP bar request (the scan feed, ending 16 minutes back) and a recent bar request on
  `alpaca_data_feed`, the stand-in for admission's real-time IEX latest trade and quote. Its status is the
  worse of the two and the message names both. `details.access` replaces `recent_access` with one entry
  per probe (`scan_bars`, `quotes`), each with its `feed`, a `delayed` flag, `access` and either
  `observations` or `error_type` and `http_status`. The component name, readiness and the quiet-hours
  lists are unchanged; under `configured` the single recent probe and its `recent_access` detail are
  unchanged.
- **Scan journal.** Every `scan_candidates_ranked` event carries a top-level `bars` block:
  `{"feed": "alpaca:sip", "end_delay_minutes": 16}` under `sip_delayed`, `{"feed": "alpaca:<feed>",
  "end_delay_minutes": null}` under `configured`. An event without it was read on the configured feed
  (IEX in production), so the block marks the IEX-to-SIP boundary in the evidence.
- **Card statistics relabel.** The next `card_stats` snapshot relabels its whole 180-day window on
  delayed SIP hourly bars: candidates selected on IEX before the switch are then labelled on SIP. SIP labels
  are closer to the consolidated tape and match the SIP prior, but a key's posterior can move with no new
  card, and the card caveat reads "live record (sip)" ([card evidence](card-evidence.md#limits)).
- **Verify after deploy:**
  - the next suggestion scan's `dynamic` block and `dynamic_universe_built` event carry `feed: sip`, and
    its `scan_candidates_ranked` event carries `bars: {feed: alpaca:sip, end_delay_minutes: 16}`;
  - the active `uv run copilot doctor` reports market data OK ("Delayed alpaca:sip request (ending 16 min
    ago) permitted; recent alpaca:iex request permitted"), and `doctor --readiness` stays ready;
  - no yfinance fallback in bar evidence: no bar frame carries another feed's label. A
    `fallback_triggered` log with `failed_provider: alpaca` is now also emitted for a failed single-source bar
    read (as "none (all exhausted)") and for price cascades, so it is not itself a bar fallback; check the
    bar evidence below, and that day's `market-data/<date>/*/manifest.json` requests carry
    `feed: alpaca:sip` with `end_inclusive` at least 16 minutes before `requested_at` (a failed
    `result.json` with `http_status: 403` means the clamp is missing);
  - `raw_setups` in the `scan_candidates_ranked` funnel in line with the SIP replay: about 3 a scan in
    this tape, against about 1 on IEX;
  - the card-stats relabel: on the day the first SIP snapshot lands (after 08:30 New York),
    `uv run copilot db events --stream card_stats --limit 2` returns it (`feed: sip`) and the last IEX
    snapshot (`feed: iex`). For each key apply the send rule
    ([card evidence](card-evidence.md#send-policy): `n_mature` at least `card_policy.min_mature_cards`,
    no `n_fetch_failed` or `n_unresolved`, `posterior_mean` below `card_policy.min_measured_ev`) to both.
    A key whose withhold decision flips between the two is the relabel, not new evidence: record it with
    the deployment evidence rather than acting on it as a change in the strategy's record.

### Separate prospective IEX feed

Desk `alpha_pipeline.observations.feed` and `alpha_pipeline.decisions.feed` select
`alpaca:iex` for SPY/QQQ independently from the SIP trading data setting. The
[fixed IEX controls](alpha-iex-forward.md) use new identities; SIP failures remain
retained and are reported as an uncollected feed. Import is explicit after deployment.
Verify actual coverage and scores separately from worker readiness.

### Equity universe research command

`copilot alpha universe-snapshot config/research/prospective-equity-300-v2.json
--output NEW_PRIVATE_DIRECTORY` is an explicit metadata-only research operation. It
charges one attempt and retains failures; it does not add the selected symbols to
trading scans, launch a poller, send messages or fetch prices. The [September 17
capture](alpha-equity-universe.md#actual-metadata-capture--september-17-2026) selected
300 candidates. Keep source/artifact files private and bind later studies to the hash.

`alpha liquidity-study` now applies a frozen daily liquidity/coverage screen to the
complete [dated equity cohort](alpha-equity-universe.md#daily-liquidity-and-coverage-screen).
It reuses the daily study service and diagnostic journal, with bounded paced reads,
immutable member checkpoints and fail-closed selection. IEX activity is source-specific;
this development screen neither establishes historical membership nor qualifies alphas.

`copilot alpha forecast-study PROTOCOL --selection COMPLETED_LIQUIDITY_DIRECTORY --output NEW_PRIVATE_DIRECTORY` runs the [screened-cohort development study](alpha-panel-forecasts.md). The frozen matrix is charged and every acquired member/date excluded before reads. Keep artifacts private; this command neither promotes alphas nor sends messages/orders. It does not start a daemon or poller. Existing output directories cannot be overwritten.

### Retained forecast comparisons

`alpha forecast-controls PROTOCOL --parent FORECAST_DIR --output NEW_DIR` is an explicit operator research command, not a daemon/poller. It reads verified local artifacts after durable trial reservation, excludes all inspected parent members, and writes private diagnostic evidence. It has no provider, broker or Telegram composition and grants no promotion authority. Keep the output directory outside Git; see the [research contract](alpha-forecast-controls.md).

## Account risk on deployment

The first reconciled checkpoint after enabling [account risk](account-ledger.md#cash-flow-adjusted-drawdown-and-entry-admission) establishes its dated baseline; historical peaks are not inferred. Verify `db ledger` risk availability and the passive runtime verifier after restart. Accounting readiness includes risk validity. Derived drawdown can block new entries without setting the emergency halt; `/resume` cannot waive it. Broker-held protection, closes and reconciliation continue. Preserve the journal when investigating corrections or transfer-classification failures.

### Broker capacity admission

[Entry capacity](entry-capacity.md) adds no migration or daemon. Configured planned
stop risk defaults to 2% of the lesser of mandate and observed equity, with the
drawdown multiplier (the shared `aggregate_stop_risk` rule, [risk policy](risk-policy.md));
evidence defaults to a 30-second age from the first read.
Missing funding, current borrow status or exact working protection refuses new risk.
An unrelated order or partially reconciled fill requires review, not a blind retry.
Use retained entry result/submission evidence and the existing outbox to diagnose it.

Admission captures account, positions and orders twice and refuses if account restrictions, or
cash, inventory or orders, moved between the reads (marks, equity and buying power may move). A sibling entry filling inside that window used to refuse the entry
(2026-12-03, `Conflicting duplicate entry order evidence`). A torn capture is now read
again, GETs only, up to `execution.entry_capture_attempts` (3) captures, 1 s apart
(`execution.entry_capture_retry_delay_seconds`); only a coherent capture admits. Retries only age
the evidence, so the binding limit is `entry_evidence_max_age_seconds` (30 s), tighter than the
60 s lease. The log line
`entry_capture_retried` marks each re-read with its `torn` kind (`account`, `inventory`,
`orders` or `duplicate`), and `entry_order_evidence_conflict` names the order and the
differing `fields` of a duplicate conflict; a conflict whose `fields` include `parent_order_id` is
structural (it cannot heal by re-reading): reconcile rather than wait. A final `Conflicting duplicate entry order
evidence` or `... changed during entry capture` refusal means the reads ran out while the
broker was still moving; the entry is not attempted again automatically. Any other
capture error is not retried.

Deployment verification checks passive readiness, current revision, broker positions,
protection and Telegram polling/menu registration. It does not submit a test trade.
A closed regular session prevents live entry preflight; loopback SDK and disposable
PostgreSQL tests separately exercise success, refusal and race behavior. Record these
limits independently of a healthy service or current market-data connection.


## Offline research isolation

`alpha power-study` is synthetic and artifact-only: it constructs no runtime DB,
provider, broker or notifier. `alpha factor-controls` reads verified retained data
and deliberately records its real research attempt in the configured alpha journal.
It reserves trials/exclusions before reading observations, while issuing no provider
requests, broker orders or Telegram messages. Neither command starts a daemon or
poller, qualifies an alpha or grants shadow credit. Run substantial studies in a
separate process with bounded numerical threads and monitor the existing daemon.

## Prospective native-daily research

The [daily panel collector](alpha-daily-panel.md) is an independently configured
worker in the existing daemon. `alpha_daily_panel` readiness tracks completed
worker checks (including idle); usable forecast/outcome counts are separate in
`alpha status` and `alpha forward`. It neither starts a Telegram poller nor submits
orders. Its protocol path and campaign identity are explicit and immutable after
enrollment. Day-close timing, expiry and private-artifact recovery are in the guide.

`comparison_protocol_paths` predeclares independent daily baseline portfolios using
that same worker and data capture. Each companion enrollment charges its declared
hypotheses once and becomes immutable; removing its file from configuration does
not withdraw the enrollment or abandon pending outcomes. Primary and baseline
results have separate counts in `alpha forward` and `/alphas`. Keep the parent
protocol fixed until a supported campaign retirement/draining workflow exists.
