import asyncio

from copilot.incident_queue import IncidentQueue
from copilot.state import Alert


def _alert(service: str = "gateway") -> Alert:
    return Alert(name="HighErrorRate", service=service)


def test_duplicates_and_overflow_are_refused():
    queue = IncidentQueue(max_pending=2)
    assert queue.offer("a", _alert()) == "queued"
    assert queue.offer("a", _alert()) == "duplicate"
    assert queue.offer("b", _alert()) == "queued"
    assert queue.offer("c", _alert()) == "full"
    assert queue.waiting == 2


async def test_incidents_run_one_at_a_time_in_order_and_failures_do_not_stop_the_worker():
    queue = IncidentQueue(max_pending=5)
    order: list[str] = []
    running = 0
    peak = 0

    async def handler(incident_id: str, alert: Alert) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        order.append(incident_id)
        running -= 1
        if incident_id == "b":
            raise RuntimeError("ollama went away")

    for incident_id in "abc":
        queue.offer(incident_id, _alert())
    worker = asyncio.create_task(queue.work(handler))
    await asyncio.wait_for(queue._queue.join(), timeout=2)
    worker.cancel()

    assert order == ["a", "b", "c"]
    assert peak == 1
    assert queue.running is None and queue.waiting == 0


async def test_an_incident_being_investigated_is_not_queued_again():
    queue = IncidentQueue(max_pending=5)
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(incident_id: str, alert: Alert) -> None:
        started.set()
        await release.wait()

    queue.offer("a", _alert())
    worker = asyncio.create_task(queue.work(handler))
    await started.wait()
    assert queue.running == "a"
    assert queue.offer("a", _alert()) == "duplicate"
    release.set()
    worker.cancel()
