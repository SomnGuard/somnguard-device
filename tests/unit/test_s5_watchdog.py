import asyncio
import threading

from app.common.watchdog import start_loop_watchdog, stop_loop_watchdog


def test_watchdog_without_running_loop_returns_stopped_event():
    stopped = start_loop_watchdog()
    assert isinstance(stopped, threading.Event)
    assert stopped.is_set()


def test_watchdog_runs_and_stops_inside_event_loop():
    async def scenario():
        stop_event = start_loop_watchdog(check_interval_sec=0.01, stall_after_sec=0.2)
        await asyncio.sleep(0.03)
        await stop_loop_watchdog(stop_event)
        assert stop_event.is_set()

    asyncio.run(scenario())
