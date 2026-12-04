"""Entry capture re-read settings: defaults and bounds."""

import pytest

from agentic_trader.config import ExecutionConfig


def test_defaults():
    config = ExecutionConfig()
    assert (config.entry_capture_attempts, config.entry_capture_retry_delay_seconds) == (3, 1.0)


@pytest.mark.parametrize(
    "bad",
    [
        {"entry_capture_attempts": 0},
        {"entry_capture_attempts": 4},
        {"entry_capture_retry_delay_seconds": -0.1},
        {"entry_capture_retry_delay_seconds": 3.5},
        {"entry_capture_retry_delay_seconds": float("inf")},
        {"entry_capture_retry_delay_seconds": float("nan")},
    ],
)
def test_invalid_values_are_rejected(bad):
    with pytest.raises(ValueError):
        ExecutionConfig(**bad)
