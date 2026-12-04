import json
import logging

from agentic_trader.runtime import RuntimeLogFormatter


def test_capture_log_retains_ids_needed_to_find_durable_evidence():
    record = logging.makeLogRecord(
        {
            "msg": "Session observation retained",
            "levelname": "INFO",
            "name": "copilot",
            "event": "alpha_session_observation",
            "observation_id": "capture-id",
            "status": "unavailable",
            "artifact_hash": "abc123",
            "unrelated_secret": "must-not-appear",
        }
    )
    rendered = RuntimeLogFormatter().format(record)
    payload = json.loads(rendered)
    assert payload["observation_id"] == "capture-id"
    assert payload["artifact_hash"] == "abc123"
    assert payload["status"] == "unavailable"
    assert "unrelated_secret" not in rendered


def test_entry_capture_diagnostic_fields_reach_production_logs():
    conflict = logging.makeLogRecord(
        {
            "msg": "Entry order evidence conflicts between reads",
            "levelname": "WARNING",
            "name": "agentic_trader.broker.alpaca",
            "event": "entry_order_evidence_conflict",
            "order_id": "order-1",
            "fields": ["status", "parent_order_id"],
        }
    )
    retried = logging.makeLogRecord(
        {
            "msg": "Entry capture read across a broker change; re-reading",
            "levelname": "INFO",
            "name": "agentic_trader.broker.alpaca",
            "event": "entry_capture_retried",
            "attempt": 1,
            "torn": "orders",
        }
    )
    first = json.loads(RuntimeLogFormatter().format(conflict))
    second = json.loads(RuntimeLogFormatter().format(retried))
    assert first["order_id"] == "order-1"
    assert first["fields"] == ["status", "parent_order_id"]
    assert second["attempt"] == 1
    assert second["torn"] == "orders"
