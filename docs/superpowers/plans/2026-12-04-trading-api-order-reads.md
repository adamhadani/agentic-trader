# Trading-API order reads Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop re-reading immutable replaced stop orders on every reconciliation pass, and re-capture (GETs only)
an entry admission capture torn by broker state moving.

**Architecture:** An in-process, LRU-bounded memo of `replaced` leaf orders in `AlpacaBroker`. It is fed and read
by `_current_order` and the `observe_orders` traversal, so a chain costs one read of its live tail per walk. A
bounded capture loop in `AlpacaBroker.entry_market_context` treats four existing "moved while reading" refusals as
tears and reads the whole capture again. It commits only a coherent capture and otherwise raises today's message.

**Tech Stack:** Python 3.14, alpaca-py SDK, pydantic config, pytest with the loopback `alpaca_http` venue
(`tests/integration/conftest.py`).

**Spec:** `docs/superpowers/specs/2026-12-04-trading-api-order-reads-design.md` (read it; it is the authority).
Evidence: `docs/trading-api-order-reads-2026-12-04.md`.

## Global Constraints

- **Memo admission.**
  - Only an order with status `replaced`, a non-empty `replaced_by`, empty or absent `legs`, and a non-empty `id`
    is ever stored.
  - `filled`, `canceled`, `expired` and `rejected` orders, and any order with legs, are never stored.
  - Nested roots, tails and listings are read live exactly as today.
- **Memo store.**
  - The capacity is `ALPACA_REPLACED_ORDER_MEMO_SIZE = 4096`, in `agentic_trader/constants.py` next to
    `ALPACA_MAX_REPLACEMENT_CHAIN`. It is imported into `broker/alpaca.py`.
  - It is a least-recently-used memo: a hit refreshes recency, and an insert past capacity evicts the oldest entry.
- **Chain checks.** Every hop, memoized or read, keeps the returned-ID check, the cycle check, the identity check
  (symbol, side, type) and the `ALPACA_MAX_REPLACEMENT_CHAIN` hop limit. The limit counts memoized hops.
- **Hop reads** in `_current_order` use `GetOrderByIdRequest(nested=True)`.
- **Threading.** The memo is touched only on the event-loop thread, never inside `asyncio.to_thread`.
- **Capture config.** In `ExecutionConfig`:
  - `entry_capture_attempts: int = Field(default=3, ge=1, le=3)`;
  - `entry_capture_retry_delay_seconds: float = Field(default=1.0, ge=0, le=3, allow_inf_nan=False)`.
  These are code defaults only; `config/config.yaml` is unchanged.
- **Tear kinds and messages** (the messages are unchanged from today):
  - `duplicate`: "Conflicting duplicate entry order evidence";
  - `account`: "Account restrictions or cash changed during entry capture";
  - `inventory` and `orders`: "Broker inventory or orders changed during entry capture".
  No other error is retried.
- **After the last attempt** a plain `ValueError` (`type(exc) is ValueError`) is raised with the same message.
- **Log events.**
  - `entry_capture_retried` (INFO), with extras `attempt` (int) and `torn` (the kind).
  - `entry_order_evidence_conflict` (WARNING), with extras `order_id` and `fields`: a sorted list of the names
    that differ, including `parent_order_id` on a parent mismatch.
  Order IDs may appear in logs only, never in exception messages, readiness, Telegram or journal text.
- **Safety.** GETs only. No POST, PATCH or DELETE is retried. No migration.
- **Workflow.** Implementers stage only (`git add`), never commit. Run `uv run pre-commit run --all-files` before
  reporting.
- **Docs are bundled.** No local absolute paths in committed files.

## Review Focus

1. A memoized hop must never stand in for a mutable order. A `held` or `new` tail is always read, and a tail that
   fills between passes must surface as an exit (Task 1 test 3).
2. A nested entry root read with `nested=True` that is `filled` must never be memoized. Its legs are exit evidence
   (Task 1 tests 3 and 7).
3. A tear on the last attempt must still refuse with today's message and type. Retries must not swallow a
   non-tear error (Task 2 tests 3 and 5).
4. The context must be built only from the final coherent attempt, never from a mix of attempts (Task 2 test 1
   asserts the last attempt's values).
5. The existing 1 ms skew and 2 ms fail-closed tests in `tests/integration/test_entry_evidence.py` must pass
   unchanged (Task 2 step 4).

---

### Task 1: Replaced-order memo

**Files:**
- Modify: `agentic_trader/constants.py` (add `ALPACA_REPLACED_ORDER_MEMO_SIZE = 4096` after line 384)
- Modify: `agentic_trader/broker/alpaca.py`:
  - `__init__` (around line 91);
  - `observe_orders` (around lines 645–711);
  - `_current_order` (around lines 1427–1446);
  - new helpers next to `_current_order`.
- Modify: `CLAUDE.md`, contract 3 ("Broker evidence"): one sentence saying replaced orders are immutable, the
  Alpaca adapter remembers them in-process (LRU-bounded), and tails and nested parents are always read.
- Modify: `docs/production.md`, under `### Broker transport and stop replacement`: a short paragraph on the
  trading-API limit (200 requests a minute), the `alpaca_get_rate_limited` event, the memo, and the one-time cold
  walk after a restart. Link to `trading-api-order-reads-2026-12-04.md`.
- Test (new): `tests/integration/test_replaced_order_memo.py`

**Interfaces:**
- Produces:
  - `AlpacaBroker._replaced_orders: collections.OrderedDict[str, Any]`, initialised in `__init__`;
  - `AlpacaBroker._remember_replaced(self, order: Any) -> None`, which applies the admission rule and ignores
    anything else;
  - `AlpacaBroker._remembered_order(self, order_id: str) -> Any | None`, which returns the stored object and
    refreshes recency, or `None`.
  Task 2 does not use them.
- Consumes: `self._field`, `self._enum`, `AlpacaOrderStatus.REPLACED`, `GetOrderByIdRequest`.

**Test helpers** (in the new test file):
- `_chain(venue, payload, interiors: int, tail_status: str) -> list[str]` turns `venue.stop` into the head of a
  chain:
  - it sets `venue.stop["status"] = "replaced"`;
  - it creates `interiors` replaced stop orders (`type="stop"`, `side="sell"`, `symbol="SPY"`, decreasing
    `stop_price` from 96), each `replaces` the previous one with `replaced_by` linked;
  - it ends in one tail with `status=tail_status`;
  - it registers every order in `venue.orders` and returns `[stop_id, *interior_ids, tail_id]`.
- `_reads(venue, ids) -> int` counts `("GET", f"/v2/orders/{id}")` calls in `venue.calls` for the given IDs.
- A tracked position dict for `reconcile_positions`: `{"id": 1, "broker_order_id": venue.entry["id"], "contract":
  "SPY", "direction": "LONG", "quantity": 10}`.

- [ ] **Step 1: Write the failing tests** (async, using the `alpaca_http`, `broker_order_payload` and
  `entry_request` fixtures; copy `entry_request` from `test_entry_evidence.py` or move it to the conftest):
  1. `test_entry_evidence_reads_interiors_once_then_only_the_live_tail`: build a chain with 4 interiors and a
     `held` tail, then call `entry_market_context(entry_request, entry_order_ids=(entry_id,))`.
     - Each interior has `_reads == 1` (the head stop comes from the nested root and is never read by ID); the
       tail has `_reads == 2` (two `_entry_orders` per capture).
     - Clear `venue.calls` and call again. Now `_reads(interiors) == 0`, `_reads([tail]) == 2`, and the root is
       still read by ID twice.
  2. `test_journal_refresh_second_pass_reads_no_interior`: build a chain with 4 interiors and a `held` tail.
     - The first `observe_orders([entry_id])` returns observations A. Clear `venue.calls`; the second call returns
       B.
     - On the second pass, `_reads(interiors) == 0`, `_reads([tail]) == 1` and `_reads([entry_id]) == 1`.
     - The two passes return the same observations: `{o.order_id: o for o in A} == {o.order_id: o for o in B}`.
  3. `test_reconcile_reads_the_root_every_pass_and_sees_a_tail_fill`: build a chain with 2 interiors and a `held`
     tail.
     - `reconcile_positions([pos])` returns `[]`.
     - Set the tail to `filled`, with `filled_qty="10"`, `filled_avg_price="96"` and `filled_at` now. Reconcile
       again: one event whose `broker_order_id` is the tail, with `exit_reason == ExitReason.STOP_LOSS`.
     - The root is read by ID with `nested=True` once on each pass.
  4. `test_canceled_tail_is_read_on_every_pass`: build a chain with 3 interiors and a `canceled` tail, then call
     `observe_orders([entry_id])` twice. The tail has `_reads == 2` and each interior has `_reads == 1`.
  5. `test_cycle_behind_memoized_hops_fails_closed`: build a chain with 2 interiors and a `held` tail, and walk it
     once through `entry_market_context`. Then set the tail to `status="replaced"` with `replaced_by` = the stop's
     ID. `entry_market_context` raises `ValueError` matching `[Cc]yclic`.
  6. `test_identity_mismatch_on_a_new_tail_behind_memoized_hops_fails_closed`: build a chain with 2 interiors and
     a `held` tail, and walk it once. Then replace the tail with a new order with `side="buy"` and link it. The
     next call raises `ValueError` matching `Replacement identity`.
  7. `test_memo_admits_only_leafless_replaced_orders_with_a_successor`: call `broker._remember_replaced` with
     dicts. Only the last one is stored:
     - a filled leaf;
     - a canceled leaf;
     - a replaced order without `replaced_by`;
     - a replaced order with `legs=[{...}]`;
     - a filled root with legs;
     - a replaced leaf with `replaced_by`.
     `broker._remembered_order` returns `None` for the first five and the stored object for the last.
  8. `test_memo_evicts_the_least_recently_used_order_past_capacity`: monkeypatch
     `agentic_trader.broker.alpaca.ALPACA_REPLACED_ORDER_MEMO_SIZE` to 2. Remember `a` and `b`, touch `a` through
     `_remembered_order`, then remember `c`. `b` is gone, and `a` and `c` remain.
  9. `test_hop_reads_request_nested_orders`: after test 1's first call, every by-ID GET of an interior or the tail
     has query `{"nested": ["True"]}`.
- [ ] **Step 2: Run them and see them fail.**
  Run `uv run pytest tests/integration/test_replaced_order_memo.py -q`.
  Expected: tests 1, 2, 4 and 9 fail on read counts or the query, and tests 7 and 8 fail on the missing
  attributes. Tests 3, 5 and 6 may already pass; they pin safety.
- [ ] **Step 3: Implement it.** Add the constant, the store and the two helpers.
  - `_current_order` feeds its input to `_remember_replaced`. Each hop uses `self._remembered_order(next_id)` or a
    `nested=True` read, then runs the returned-ID check and feeds `_remember_replaced`. The cycle check, the
    identity check and the hop limit are unchanged.
  - In `observe_orders`, `collect()` feeds every object it visits (roots and legs) to `_remember_replaced`. The
    traversal uses `self._remembered_order(order_id)` before reading.
  - Update the docs listed under **Files**.
- [ ] **Step 4: Run the tests and see them pass.**
  Run `uv run pytest tests/integration/test_replaced_order_memo.py tests/integration/test_entry_evidence.py
  tests/execution/test_position_closing.py tests/broker -q`. All pass.
- [ ] **Step 5: Check and stage.** Run `uv run pre-commit run --all-files`. Then run `git add` on the files above;
  do not commit.

### Task 2: Torn entry capture re-read

**Files:**
- Modify: `agentic_trader/config.py` (`ExecutionConfig`, near `entry_preflight_lease_seconds`, around line 941)
- Modify: `agentic_trader/broker/alpaca.py`:
  - `_entry_orders` (around lines 453–517), the duplicate-conflict raise;
  - `entry_market_context` (around lines 519–604), the capture block;
  - a private tear exception at module level near `ENTRY_EVIDENCE_TIMESTAMP_TOLERANCE`.
- Modify: `tests/integration/conftest.py`: in `alpaca_http`, set
  `app_config.execution.entry_capture_retry_delay_seconds = 0`, beside the other `app_config.execution` settings.
- Modify: `CLAUDE.md`, contract 1, right after the "(an import torn by a fill is read again, …)" parenthesis: an
  entry capture torn by broker state moving (a sibling fill) is captured again, GETs only, up to
  `execution.entry_capture_attempts` captures, and only a coherent capture admits.
- Modify: `docs/production.md`, under `### Broker capacity admission`: a paragraph modelled on the
  `ledger_import_retried` paragraph. It names `entry_capture_retried` and `entry_order_evidence_conflict`, the
  defaults (3 captures, 1 s apart), and the meaning of a final "Conflicting duplicate…" or "…changed during entry
  capture" refusal (the reads ran out while the broker was still moving).
- Test: `tests/integration/test_entry_evidence.py` (append); new `tests/config/test_entry_capture_config.py`

**Interfaces:**
- Produces:
  - `ExecutionConfig.entry_capture_attempts`;
  - `ExecutionConfig.entry_capture_retry_delay_seconds`;
  - a private `_EntryCaptureTorn(ValueError)` with `kind: str`.
- Consumes: the Task 1 memo indirectly. No new interface.

- [ ] **Step 1: Write the failing tests.**
  1. `test_capture_torn_by_a_sibling_partial_fill_is_captured_again`:
     - **Setup.** Set `venue.take_profit` to `status="partially_filled"`, `filled_qty="4"`, `updated_at` now. Use
       an override so that the first OPEN `GET /v2/orders` returns a stale copy (`status="new"`,
       `filled_qty="0"`, `updated_at` 1 s earlier) and later OPEN calls return `[venue.take_profit]` as it is now.
     - **Result.** `entry_market_context(..., entry_order_ids=(entry_id,))` returns a context whose take-profit
       observation is `partially_filled` with filled quantity 4.
     - **Calls.** There are 3 OPEN list GETs (attempt 1 stops at the first `_entry_orders`; attempt 2 makes 2).
       Every call in `venue.calls` is a GET.
     - **Logs (`caplog`).** One INFO record with `event == "entry_capture_retried"`, `attempt == 1` and
       `torn == "duplicate"`. One WARNING record with `event == "entry_order_evidence_conflict"`, `order_id` = the
       take-profit ID, and `fields` containing `"status"`, `"filled_quantity"` and `"updated_at"`.
  2. `test_capture_torn_between_reads_is_captured_again`, parametrized over `account`, `inventory` and `orders`.
     On attempt 1 only, change state between the first and second reads of that kind:
     - **account:** the second `/v2/account` GET returns `cash` changed;
     - **inventory:** the second `/v2/positions` GET returns `qty` changed by 1, with cost basis changed to match;
     - **orders:** on the second by-ID root GET, `venue.stop` goes from `held` to `new` with a later `updated_at`.
     Attempt 2 is stable at the new values. The call returns a context built from the new values. There is one
     `entry_capture_retried` record with `torn` equal to the parameter.
  3. `test_capture_torn_on_every_attempt_refuses_with_todays_message`: a persistent 2 ms skew override (as in the
     existing fail-closed test). The call raises with `type(exc) is ValueError` and message "Conflicting duplicate
     entry order evidence". There are 3 OPEN list GETs and two `entry_capture_retried` records.
  4. `test_single_capture_attempt_does_not_retry`: `entry_capture_attempts = 1` with the persistent skew. It
     raises after 1 OPEN list GET, with no retry record.
  5. `test_non_tear_capture_errors_are_not_retried`: `venue.take_profit["qty"] = None`. It raises `ValueError`
     after 1 OPEN list GET, with no retry record.
  6. In the new `tests/config/test_entry_capture_config.py`: the defaults are `(3, 1.0)`. These are rejected:
     `entry_capture_attempts` 0 and 4; `entry_capture_retry_delay_seconds` -0.1, 3.5, `inf` and `nan`.
- [ ] **Step 2: Run them and see them fail.**
  Run `uv run pytest tests/integration/test_entry_evidence.py tests/config/test_entry_capture_config.py -q`.
  Expected: tests 1, 2 and 6 fail; tests 3 to 5 fail on the call counts and records.
- [ ] **Step 3: Implement it.**
  - **Config fields** as in Global Constraints.
  - **`_EntryCaptureTorn`.**
  - **`_entry_orders` duplicate branch.** Compute the differing field names: material fields from the
    `model_dump` comparison, timestamps beyond `ENTRY_EVIDENCE_TIMESTAMP_TOLERANCE`, and `parent_order_id` on a
    parent mismatch. Log the WARNING, then raise `_EntryCaptureTorn` (kind `duplicate`) with today's message.
  - **`entry_market_context`.** Loop the six-read block and its comparisons over
    `range(1, entry_capture_attempts + 1)`. The comparisons raise `_EntryCaptureTorn` with kinds `account`,
    `inventory` and `orders`. Check inventory before orders; if both differ, the kind is `inventory`.
    - Before the last attempt: log INFO and `await asyncio.sleep(delay)`.
    - On the last attempt: `raise ValueError(str(exc)) from exc`.
    - Clock and asset reads happen before the loop. Trade and quote reads happen after it, from the passing
      attempt's values.
  - **Conftest delay.** Set the retry delay to 0 in `alpaca_http`.
  - **Docs** as listed under **Files**.
- [ ] **Step 4: Run the tests and see them pass.**
  Run `uv run pytest tests/integration/test_entry_evidence.py tests/integration/test_replaced_order_memo.py
  tests/config tests/execution tests/agent/test_auto_entry_end_to_end.py -q`.
  All pass, including the unchanged `test_duplicate_leg_with_sub_millisecond_timestamp_skew_is_the_same_order` and
  `test_duplicate_leg_with_material_timestamp_difference_still_fails_closed`.
- [ ] **Step 5: Check and stage.** Run `uv run pre-commit run --all-files`. Then run `git add`; do not commit.
