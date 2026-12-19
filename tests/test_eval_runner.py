"""Tests for eval/runner.py — driver.ask retry behaviour."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from eval.runner import ask_with_retry
from eval.systems import DriverResponse


def _ok_response():
    return DriverResponse(text="ANSWER: a", latency_seconds=0.1)


def _make_driver(side_effect):
    driver = type("Driver", (), {})()
    driver.ask = AsyncMock(side_effect=side_effect)
    return driver


def test_ask_with_retry_returns_first_success():
    driver = type("Driver", (), {})()
    driver.ask = AsyncMock(return_value=_ok_response())

    result = asyncio.run(ask_with_retry(driver, "question", attempts=3, base_delay=0))

    assert result.text == "ANSWER: a"
    assert driver.ask.await_count == 1


def test_ask_with_retry_retries_transient_failures():
    driver = _make_driver([RuntimeError("boom"), _ok_response()])

    result = asyncio.run(ask_with_retry(driver, "question", attempts=3, base_delay=0))

    assert result.text == "ANSWER: a"
    assert driver.ask.await_count == 2


def test_ask_with_retry_exhausts_attempts_and_raises_last_error():
    driver = _make_driver(RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(ask_with_retry(driver, "question", attempts=3, base_delay=0))

    assert driver.ask.await_count == 3


def test_ask_with_retry_backoff_sleeps_between_attempts(capsys):
    driver = _make_driver([RuntimeError("boom"), _ok_response()])

    import eval.runner as runner

    original_sleep = runner.asyncio.sleep
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    runner.asyncio.sleep = fake_sleep
    try:
        result = asyncio.run(
            ask_with_retry(driver, "question", attempts=3, base_delay=2.0)
        )
    finally:
        runner.asyncio.sleep = original_sleep

    assert result.text == "ANSWER: a"
    # Exponential backoff: base_delay * 2**(attempt - 1)
    assert sleeps == [2.0]

    # Retry progress is logged to stderr
    captured = capsys.readouterr()
    assert "attempt 1/3" in captured.err
    assert "retrying in 2s" in captured.err
