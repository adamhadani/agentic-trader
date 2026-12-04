# Trading-API order reads — design (2026-12-04)

Operator go: 2026-12-04 ("go"), on the recommendation in the [diagnosis](../../trading-api-order-reads-2026-12-04.md).
Standing trust applies ("go with your recommended approaches"), so the approach below is the controller's call.

## Intent

The desk is over Alpaca's trading-API rate limit at the busiest moments of the session, and that cost an
auto-entry on 2026-12-03. Two defects, one cause:

1. **Read load.** Every reconciliation pass re-reads each trailing-stop replacement chain hop by hop, one
   `GET /v2/orders/{id}` per replaced stop, in the order journal refresh and again in exit reconciliation. A
   winner ratchets about six times a session, so the per-pass cost grows with every ratchet and stays while the
   chain is inside the 7-day journal window, even after the position closes. Each stream trade update runs a full
   pass (`on_stream_trade_update` → `monitor_positions`, a documented contract this change keeps), so a new
   bracket's handful of stream updates multiplies the cost. The result: 429s, skipped position checks and stream
   evidence journaled minutes late.
2. **Torn entry capture.** Entry admission captures account, positions and orders twice and refuses if the broker
   state moved while it read. On 2026-12-03 HD (entered 4 s earlier by the same sweep) partially filled inside
   MTDR's capture, so MTDR was refused with "Conflicting duplicate entry order evidence". A sibling entry filling
   during the next entry's capture is the normal pattern of the auto-entry sweep, not an anomaly.

## Goals

- A replacement chain costs at most one by-ID read per walk (its live tail) once this process has seen its
  interior. Steady-state reads per pass no longer grow with ratchets.
- An entry capture torn by broker state moving is captured again, GETs only, up to a configured number of
  captures. Only a capture that is coherent end to end admits.

## Non-goals

- No change to the monitor cadence or the one-pass-per-stream-update contract.
- No trading-API request pacer. Volume is the defect.
- No memo for `filled`, `canceled`, `expired` or `rejected` orders, and none for any order with legs. A filled
  bracket entry's nested legs are the live exit evidence.
- No memo persisted across restarts and none seeded from the order journal. Broker evidence comes from broker
  reads.
- No change to `ALPACA_MAX_REPLACEMENT_CHAIN` (see Follow-up).

## Anti-goals (a failure even if the tests pass)

- Anything that can hide an exit, a fill, a live stop or a new replacement.
- Loosening `_same_entry_order`, or merging two reads taken at different instants into one capture.
- Retrying a POST, PATCH or DELETE. Every re-read here is a GET.
- A new migration, or order IDs or field values in readiness, Telegram or journal text (logs may carry them).

## Approaches considered

1. **Memoize replaced orders, re-capture a torn entry (chosen).** A `replaced` order with `replaced_by` set is
   immutable at Alpaca. Remembering it removes the chain interiors, which are almost all of the cost, without
   trusting anything mutable. The torn capture follows the #161 pattern for a torn ledger import: re-read the
   whole capture, commit only a coherent one.
2. **Pace trading-API GETs.** This keeps the volume and turns 429 waits into self-imposed waits. The position
   check would still run late, and the capture would take longer, so it would tear more often.
3. **Merge the two reads of an entry order (keep the later one).** Capacity (`execution/capacity.py:_exposure`)
   pairs an entry root's status and `filled_quantity` with the positions read, which is taken between the two
   order captures. A working unfilled root on a symbol already held is refused as an overlap. Merging two instants
   could pair a fill with a position read that has not seen it. Rejected.
4. **Also skip by-ID reads for orders a listing already returned.** Live held replacements are absent from list
   reads, and `_current_order` has no listing. Once the interiors are memoized this saves about one read per
   chain and widens review on broker-evidence code. Rejected.

## Design

### A. Replaced-order memo (`broker/alpaca.py`)

- **Store.** A per-broker, in-process, LRU-bounded map from order ID to the SDK order object. Its capacity is
  `ALPACA_REPLACED_ORDER_MEMO_SIZE = 4096` in `constants.py`, next to `ALPACA_MAX_REPLACEMENT_CHAIN`. A hit
  refreshes recency; an insert past capacity evicts the least recently used entry. Eviction only costs a re-read.
- **Admission rule (one helper).** An order is remembered only if:
  - its status is `replaced`;
  - its `replaced_by` is non-empty;
  - its `legs` is empty or absent;
  - and it was read with nested semantics: a `nested=True` by-ID read, a leg of a nested object, or an order from
    a nested listing.
  Nothing else is ever stored.
- **Where it is fed.** Every order object `_current_order` sees: its input and each hop, after the hop's
  returned-ID check. Every object `observe_orders` collects, from the listings and from its by-ID reads.
- **`_current_order`.**
  - Each hop takes the remembered object for `replaced_by` if there is one, and otherwise reads it by ID.
  - Hop reads use `GetOrderByIdRequest(nested=True)`, so "no legs" means a genuine leaf on every admitted read.
    This adds no requests.
  - The returned-ID check, the cycle check, the identity check (symbol, side, type) and the hop limit apply to
    every hop, remembered or read. The hop limit keeps counting remembered hops.
- **`observe_orders` traversal.** A popped ID that is remembered is collected from the memo without a read.
  Everything else is unchanged: both listings every pass, a by-ID read for every non-memoized ID in `order_ids`
  every pass, the same traversal limit, and the same returned observations.
- **Concurrency.** The memo is read and written only on the event-loop thread, after `asyncio.to_thread`
  returns, never inside a worker thread. It needs no lock.
- **Cost.**
  - **Steady state:** one read of the live tail per open chain per walk. A closed chain still inside the journal
    window costs one read of its terminal tail per pass, because a canceled or filled tail is not memoized.
  - **After a restart:** the memo is empty, so the first pass walks every chain once, which is today's per-pass
    cost paid once.

### B. Torn entry capture (`broker/alpaca.py`, `config.py`)

- **Config.** In `ExecutionConfig`, mirroring `accounting.import_attempts`:
  - `entry_capture_attempts: int = Field(default=3, ge=1, le=3)`;
  - `entry_capture_retry_delay_seconds: float = Field(default=1.0, ge=0, le=3, allow_inf_nan=False)`.
  These are code defaults; `config/config.yaml` is unchanged.
- **Tear signal.** A private `ValueError` subclass that carries a `kind`. It is raised in exactly four places,
  each keeping today's message:

  | Kind | Raised when | Message |
  | --- | --- | --- |
  | `duplicate` | `_entry_orders` finds two reads of one order that disagree (today's two conditions) | "Conflicting duplicate entry order evidence" |
  | `account` | the account inventory identity changed during the capture | "Account restrictions or cash changed during entry capture" |
  | `inventory` | the inventory changed during the capture | "Broker inventory or orders changed during entry capture" |
  | `orders` | the orders changed during the capture | "Broker inventory or orders changed during entry capture" |

  Every other `_entry_orders` or capture error is unchanged and is never retried.
- **Conflict detail (log only).** Before raising `duplicate`, log one WARNING with `event:
  entry_order_evidence_conflict`. It carries the order ID and the names of the fields that differ: material fields
  from the dump comparison, timestamps beyond the tolerance, and `parent_order_id` on a parent mismatch.
- **Capture loop.** In `entry_market_context`, the six-read block (account, positions, orders, positions, orders,
  account) and its three comparisons run up to `entry_capture_attempts` times.
  - On a tear before the last attempt: log INFO with `event: entry_capture_retried`, `attempt` and `torn` (the
    kind), sleep the delay, and read the whole block again.
  - On the last attempt: raise a plain `ValueError` with the same message. The operator-facing text stays
    "Admission evidence unavailable (ValueError: …)".
  - The clock and asset reads stay before the loop, and the trade and quote reads after it. The context is built
    only from the attempt that passed every check.
- **Lease.** The worst case is three captures plus 2 s of delay, bounded by `entry_evidence_max_age_seconds` (30 s), the binding limit (the first read starts it; retries only age it), with `entry_preflight_lease_seconds` (60) looser.

### Docs (bundled)

- **CLAUDE.md contract 1:** next to the torn-import sentence, add that an entry capture torn by broker state
  moving is captured again, GETs only, up to `execution.entry_capture_attempts`, and only a coherent capture
  admits. **Contract 3:** add that replaced orders are immutable and the adapter remembers them in-process; tails
  and nested parents are always read.
- **`docs/production.md`:** the trading-API rate limit, the three log events (`alpaca_get_rate_limited`,
  `entry_capture_retried`, `entry_order_evidence_conflict`) and what each means.
- **[The diagnosis](../../trading-api-order-reads-2026-12-04.md):** the evidence behind this design.

## Acceptance

**Tests.** These use the loopback venue (`alpaca_http`) and count `venue.calls`.
- On a second walk of a chain of k replaced hops, `_current_order`, `observe_orders`, `reconcile_positions` and
  entry evidence make no by-ID read of an interior hop, and one read of the tail.
- A tail that is `held` on one pass and `filled` on the next is seen as filled. A `canceled` tail is read on
  every pass.
- The nested entry root is read by ID on every pass (exit evidence is never memoized).
- A cyclic chain, and an identity mismatch on a new tail behind memoized hops, still fail closed.
- Memo bounds and admission:
  - the LRU evicts past capacity;
  - non-replaced terminal orders, orders with legs and replaced orders without `replaced_by` are never stored.
- Torn capture:
  - a capture torn once (an entry order moves `new` to `partially_filled` between reads) is captured again and
    admits from the last capture;
  - a capture torn on every attempt raises today's `ValueError` message after `entry_capture_attempts` captures;
  - `attempts=1` behaves as today;
  - non-tear errors are not retried;
  - every re-read is a GET;
  - the existing 1 ms skew and 2 ms fail-closed tests pass unchanged.

**After deploy.** Restart outside the open and the scan windows. Judge in steady state, not on the first pass:
- `alpaca_get_rate_limited` lines per session near zero;
- no skipped `monitor_positions` runs;
- stream observations journaled within seconds of their broker `updated_at`;
- the next `entry_capture_retried`, when it happens, followed by an admitted entry.

## Residual risk (accepted, unchanged)

A capture can be coherent while a sibling entry is still `partially_filled`. Capacity then refuses with "Partial
entry exposure requires protection and ownership reconciliation". That is a business rule, so it is not retried.
- **History.** It has never fired since auto-entry began (2026-10-28).
- **Why retries usually avoid it.** The 1 s delay outlasts a typical partial-to-filled gap (HD's was 1.3 s).
- **What the memo changes.** It shortens a steady-state capture well below 12-03's 4 s, so captures overlap a
  sibling's fill less often to begin with.

## Follow-up for the operator (not built)

`ALPACA_MAX_REPLACEMENT_CHAIN` is 100 and counts every hop.
- **The risk.** Entry evidence walks every open leg's chain, so a position past 100 ratchets would refuse every
  new entry desk-wide, as well as its own close expansion and exit evidence.
- **How close it is.** V reached 46 replacements before closing, and DIS is at 22 after 13 sessions.
- **Options.** With the interiors memoized, a longer chain is cheap: raise the bound, or count only hops that were
  read. That is an operator decision.

## Left to the builder

Helper names, test file placement, and the exact LRU structure.
