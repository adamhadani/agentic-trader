# Trading-API order reads — December 4, 2026

**Finding.** Since 2026-12-02 the desk has run over Alpaca's trading-API rate limit at the busiest moments of each
session. Almost all of the excess reads are single-order GETs that walk trailing-stop replacement chains. Each
reconciliation pass reads every replaced stop again, one GET per hop, including stops of positions that have
already closed. On 2026-12-03 the slow, 429-throttled reads also widened the window in which entry admission
captures broker state, and a sibling entry's partial fill inside that window refused the MTDR auto-entry.

## Evidence

**Rate-limit warnings.** Counts of `alpaca_get_rate_limited` lines by UTC date:

| Date | Warnings |
| --- | ---: |
| 2026-12-01 | 8 |
| 2026-12-02 | 162 |
| 2026-12-03 | 201 |

The log has named the HTTP status since #163, and every warning on 2026-12-03 was HTTP 429, with no 504 gateway
timeouts.
- **Paths.** Of the 201, 186 were `GET /v2/orders/{id}` across 88 distinct order IDs. The rest were
  `/v2/positions` (8), `/v2/account` (4) and `/v2/account/activities` (3).
- **When.** They clustered at the open (09:32–09:36 ET) and in about ten minutes after each suggestion scan
  (10:42–10:51 and 14:42–14:50 ET).

**Whose orders.** Many of the throttled IDs were `replaced` stops. Replaced stops per position over its life:

| Position | Replaced stops | Status |
| --- | ---: | --- |
| V | 46 | closed |
| DIS | 22 | open |
| CSX | 21 | closed |
| CHYM | 17 | open |

A position's replacements stay inside the order journal's 7-day history window for up to a week after it closes,
so the window still held 38 of V's and 20 of CSX's on 2026-12-04.

**Effects on 2026-12-03.**
- `monitor_positions` was skipped 11 times because its previous run was still going.
- The order-journal refresh failed 3 times.
- Stream evidence was journaled late: HD's bracket updates (from `pending_new` at 10:42:28 ET to `filled` at
  10:42:32 ET) reached the journal between 10:43:54 and 10:49:42 ET.
- There was no halt and no broker error.

## Mechanism

These counts come from the code at `4388da0` and the journaled chain lengths; they are not measured request
counts.
- **The journal refresh walks every chain in its window.** It (`AlpacaBroker.observe_orders`) reads one order by
  ID per `replaced_by` link of every order in the window, on every pass.
- **Exit reconciliation walks the open chains again.** It (`reconcile_positions`, via `_current_order`) walks each
  open position's chain hop by hop from the original leg.
- **Per pass, that is about 135–150 single-order reads.** With 95 replaced stops in the window on 2026-12-04, the
  refresh makes about 95 reads, plus reconciliation's walk of the open chains (DIS 22, CHYM 17).
- **The limit is 200 requests a minute.** That is Alpaca's documented limit per account.
- **Stream updates multiply the passes.** Each stream trade update runs a full pass (`on_stream_trade_update` →
  `monitor_positions`). A new bracket produces several updates in its first seconds (accepted, new, partial
  fills, filled, its legs), so the open and the minutes after each scan's entries cross the limit. A winner
  ratchets its stop about six times a session, so the per-pass cost grows by the day.

## MTDR refusal (signal 107, 2026-12-03)

The insider-watch auto-entry was refused at 10:42:32 ET with "Admission evidence unavailable (ValueError:
Conflicting duplicate entry order evidence)".
- **The capture.** Entry admission reads the account, positions and orders twice, and refuses if any read of one
  order disagrees with another, or if anything moved between the two captures. MTDR's attempt began at 10:42:28.55
  and was refused at 10:42:32.49.
- **What moved.** HD, entered by the same sweep 4 s earlier, went `new` (10:42:28.45), `partially_filled`
  (10:42:31.62 and 32.36), then `filled` (10:42:32.89), according to its journaled broker `updated_at` times. So
  HD's partial fill landed inside MTDR's capture, and the two reads of HD's entry order differed in status and
  filled quantity. The refusal does not record which fields differed. The design adds that to the log.
- **History.** This is the first refusal of its kind. The only earlier "Conflicting duplicate" refusal
  (2026-09-23) was a one-microsecond timestamp serialization skew, fixed by #91. "Changed during entry capture"
  has never fired.

## Fix

See the [design](superpowers/specs/2026-12-04-trading-api-order-reads-design.md).
- **Remember replaced orders in-process.** They are immutable at Alpaca, so each chain costs one read of its live
  tail per walk.
- **Re-capture a torn entry, GETs only.** Up to `execution.entry_capture_attempts` captures, committing only a
  coherent one, the same pattern as the torn ledger import fix (#161).
