from __future__ import annotations

import asyncio

import pytest

from expense_bot.polling import MonitoredPollingRequest, cancel_task, watch_polling


class FakeApplication:
    def __init__(self) -> None:
        self.stop_calls = 0

    def stop_running(self) -> None:
        self.stop_calls += 1


@pytest.mark.asyncio
async def test_watch_polling_stops_application_when_polling_is_stale() -> None:
    application = FakeApplication()
    request = MonitoredPollingRequest()
    request.last_success_monotonic = 0.0

    await watch_polling(
        application,  # type: ignore[arg-type]
        request,
        stale_after=0.0,
        check_interval=0.0,
    )

    assert application.stop_calls == 1
    await request.shutdown()


@pytest.mark.asyncio
async def test_cancel_task_cancels_running_watchdog() -> None:
    task = asyncio.create_task(asyncio.sleep(60))

    await cancel_task(task)  # type: ignore[arg-type]

    assert task.cancelled()


@pytest.mark.asyncio
async def test_polling_deadline_cancels_stuck_request(monkeypatch) -> None:
    from unittest.mock import AsyncMock
    from telegram.error import TimedOut
    from telegram.request import HTTPXRequest

    cancelled = asyncio.Event()

    async def stuck(*args, **kwargs):
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    real_wait_for = asyncio.wait_for

    async def fast_wait_for(awaitable, timeout):
        assert timeout == 45.0
        return await real_wait_for(awaitable, timeout=0.01)

    monkeypatch.setattr(HTTPXRequest, "do_request", stuck)
    monkeypatch.setattr(asyncio, "wait_for", fast_wait_for)
    request = MonitoredPollingRequest()
    previous_success = request.last_success_monotonic
    with pytest.raises(TimedOut, match="deadline"):
        await request.do_request()
    assert cancelled.is_set()
    assert request.last_success_monotonic == previous_success
    monkeypatch.setattr(HTTPXRequest, "do_request", AsyncMock(return_value=(200, b"{}")))
    assert await request.do_request() == (200, b"{}")
    assert request.last_success_monotonic >= previous_success
    await request.shutdown()
