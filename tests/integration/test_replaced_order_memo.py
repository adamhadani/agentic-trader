"""The replaced-order memo: a stop chain costs one read of its live tail per walk."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from agentic_trader.broker.base import OrderRequest
from agentic_trader.constants import ExitReason


pytestmark = [pytest.mark.enable_socket, pytest.mark.allow_hosts(["127.0.0.1"])]


@pytest.fixture
def entry_request():
    return OrderRequest(
        symbol="SPY",
        asset_class="EQUITY",
        direction="LONG",
        quantity=1,
        entry_price=99,
        stop_loss=95,
        take_profit=110,
    )


def _chain(venue, payload, interiors: int, tail_status: str) -> list[str]:
    """Turn venue.stop into the head of a replaced chain ending in one tail."""
    ids = [venue.stop["id"]]
    previous = venue.stop
    previous["status"] = "replaced"
    for index in range(interiors + 1):
        last = index == interiors
        order = payload(
            type="stop",
            side="sell",
            symbol="SPY",
            stop_price=str(96 + index) if last else str(96 - index),
            status=tail_status if last else "replaced",
            replaces=previous["id"],
            order_class="simple",
        )
        previous["replaced_by"] = order["id"]
        venue.orders[order["id"]] = order
        ids.append(order["id"])
        previous = order
    return ids


def _reads(venue, ids) -> int:
    return sum(1 for method, path, *_ in venue.calls if method == "GET" and path in {f"/v2/orders/{i}" for i in ids})


def _position(venue) -> dict:
    return {"id": 1, "broker_order_id": venue.entry["id"], "contract": "SPY", "direction": "LONG", "quantity": 10}


async def test_entry_evidence_reads_interiors_once_then_only_the_live_tail(
    alpaca_http, broker_order_payload, entry_request
):
    venue, broker = alpaca_http
    ids = _chain(venue, broker_order_payload, 4, "held")
    interiors, tail = ids[1:-1], ids[-1]
    entry_id = venue.entry["id"]
    await broker.entry_market_context(entry_request, entry_order_ids=(entry_id,))
    for interior in interiors:
        assert _reads(venue, [interior]) == 1
    assert _reads(venue, [tail]) == 2
    assert _reads(venue, [ids[0]]) == 0
    venue.calls.clear()
    await broker.entry_market_context(entry_request, entry_order_ids=(entry_id,))
    assert _reads(venue, interiors) == 0
    assert _reads(venue, [tail]) == 2
    assert _reads(venue, [entry_id]) == 2


async def test_journal_refresh_second_pass_reads_no_interior(alpaca_http, broker_order_payload):
    venue, broker = alpaca_http
    ids = _chain(venue, broker_order_payload, 4, "held")
    interiors, tail = ids[1:-1], ids[-1]
    entry_id = venue.entry["id"]
    first = await broker.observe_orders([entry_id])
    venue.calls.clear()
    second = await broker.observe_orders([entry_id])
    assert _reads(venue, interiors) == 0
    assert _reads(venue, [tail]) == 1
    assert _reads(venue, [entry_id]) == 1
    assert {o.order_id: o for o in first} == {o.order_id: o for o in second}


async def test_reconcile_reads_the_root_every_pass_and_sees_a_tail_fill(alpaca_http, broker_order_payload):
    venue, broker = alpaca_http
    ids = _chain(venue, broker_order_payload, 2, "held")
    tail = venue.orders[ids[-1]]
    pos = _position(venue)
    assert await broker.reconcile_positions([pos]) == []
    venue.calls.clear()
    tail.update(status="filled", filled_qty="10", filled_avg_price="96", filled_at=datetime.now(UTC).isoformat())
    events = await broker.reconcile_positions([pos])
    assert len(events) == 1
    assert events[0].broker_order_id == tail["id"]
    assert events[0].exit_reason == ExitReason.STOP_LOSS
    assert _reads(venue, ids[1:-1]) == 0
    root_reads = [
        query for method, path, query, _ in venue.calls if method == "GET" and path == f"/v2/orders/{venue.entry['id']}"
    ]
    assert root_reads == [{"nested": ["True"]}]


async def test_canceled_tail_is_read_on_every_pass(alpaca_http, broker_order_payload):
    venue, broker = alpaca_http
    ids = _chain(venue, broker_order_payload, 3, "canceled")
    entry_id = venue.entry["id"]
    await broker.observe_orders([entry_id])
    await broker.observe_orders([entry_id])
    assert _reads(venue, [ids[-1]]) == 2
    for interior in ids[1:-1]:
        assert _reads(venue, [interior]) == 1


async def test_cycle_behind_memoized_hops_fails_closed(alpaca_http, broker_order_payload, entry_request):
    venue, broker = alpaca_http
    ids = _chain(venue, broker_order_payload, 2, "held")
    entry_id = venue.entry["id"]
    await broker.entry_market_context(entry_request, entry_order_ids=(entry_id,))
    venue.orders[ids[-1]].update(status="replaced", replaced_by=ids[0])
    with pytest.raises(ValueError, match="[Cc]yclic"):
        await broker.entry_market_context(entry_request, entry_order_ids=(entry_id,))


async def test_identity_mismatch_on_a_new_tail_behind_memoized_hops_fails_closed(
    alpaca_http, broker_order_payload, entry_request
):
    venue, broker = alpaca_http
    ids = _chain(venue, broker_order_payload, 2, "held")
    entry_id = venue.entry["id"]
    await broker.entry_market_context(entry_request, entry_order_ids=(entry_id,))
    old_tail = venue.orders[ids[-1]]
    new_tail = broker_order_payload(
        id=str(uuid4()), type="stop", side="buy", symbol="SPY", stop_price="97", status="held", replaces=old_tail["id"]
    )
    old_tail.update(status="replaced", replaced_by=new_tail["id"])
    venue.orders[new_tail["id"]] = new_tail
    with pytest.raises(ValueError, match="Replacement identity"):
        await broker.entry_market_context(entry_request, entry_order_ids=(entry_id,))


def test_memo_admits_only_leafless_replaced_orders_with_a_successor(alpaca_http):
    _, broker = alpaca_http
    base = {"symbol": "SPY", "side": "sell", "type": "stop"}
    cases = [
        {**base, "id": "filled", "status": "filled"},
        {**base, "id": "canceled", "status": "canceled"},
        {**base, "id": "no-successor", "status": "replaced"},
        {**base, "id": "with-legs", "status": "replaced", "replaced_by": "x", "legs": [{"id": "leg"}]},
        {**base, "id": "root", "status": "filled", "replaced_by": "x", "legs": [{"id": "leg"}]},
        {**base, "id": "leaf", "status": "replaced", "replaced_by": "next", "legs": None},
    ]
    for case in cases:
        broker._remember_replaced(case)
    assert [broker._remembered_order(c["id"]) for c in cases[:5]] == [None] * 5
    assert broker._remembered_order("leaf") is cases[5]


def test_memo_evicts_the_least_recently_used_order_past_capacity(alpaca_http, monkeypatch):
    _, broker = alpaca_http
    monkeypatch.setattr("agentic_trader.broker.alpaca.ALPACA_REPLACED_ORDER_MEMO_SIZE", 2)

    def order(order_id):
        return {"id": order_id, "status": "replaced", "replaced_by": "next"}

    broker._remember_replaced(order("a"))
    broker._remember_replaced(order("b"))
    assert broker._remembered_order("a") is not None
    broker._remember_replaced(order("c"))
    assert broker._remembered_order("b") is None
    assert broker._remembered_order("a") is not None
    assert broker._remembered_order("c") is not None


async def test_hop_reads_request_nested_orders(alpaca_http, broker_order_payload, entry_request):
    venue, broker = alpaca_http
    ids = _chain(venue, broker_order_payload, 4, "held")
    await broker.entry_market_context(entry_request, entry_order_ids=(venue.entry["id"],))
    hop_paths = {f"/v2/orders/{i}" for i in ids[1:]}
    queries = [query for method, path, query, _ in venue.calls if method == "GET" and path in hop_paths]
    assert queries
    assert all(query == {"nested": ["True"]} for query in queries)


async def test_modify_order_stop_read_back_requests_nested_orders(alpaca_http):
    venue, broker = alpaca_http
    venue.replacement_status = "held"
    result = await broker.modify_order_stop(order_id=venue.stop["id"], symbol="SPY", new_stop_price=97.0)
    assert result.success
    reads = [
        query
        for method, path, query, _ in venue.calls
        if method == "GET" and path.startswith("/v2/orders/") and path != f"/v2/orders/{venue.stop['id']}"
    ]
    assert reads
    assert all(query == {"nested": ["True"]} for query in reads)


async def test_manual_exit_read_in_reconcile_requests_nested_orders(alpaca_http, broker_order_payload):
    venue, broker = alpaca_http
    manual = broker_order_payload(type="stop", side="sell", symbol="SPY", status="canceled", order_class="simple")
    venue.orders[manual["id"]] = manual
    await broker.reconcile_positions([{**_position(venue), "broker_exit_order_id": manual["id"]}])
    queries = [q for method, path, q, _ in venue.calls if method == "GET" and path == f"/v2/orders/{manual['id']}"]
    assert queries == [{"nested": ["True"]}]
