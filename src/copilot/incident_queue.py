import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal

from .state import Alert
from .telemetry import INCIDENTS_QUEUED

log = logging.getLogger("copilot.queue")

Handler = Callable[[str, Alert], Awaitable[None]]
Offer = Literal["queued", "duplicate", "full"]


class IncidentQueue:
    """Investigations run one at a time, in the order alerts arrive.

    On one GPU, two investigations at once take as long as two in a row and each finishes
    later, so a burst of alerts waits here instead. An incident already waiting or running
    is not queued twice: Alertmanager resends firing alerts on every group interval."""

    def __init__(self, max_pending: int) -> None:
        self._queue: asyncio.Queue[tuple[str, Alert]] = asyncio.Queue(maxsize=max_pending)
        self._waiting: set[str] = set()
        self.running: str | None = None

    def offer(self, incident_id: str, alert: Alert) -> Offer:
        if incident_id in self._waiting or incident_id == self.running:
            return "duplicate"
        try:
            self._queue.put_nowait((incident_id, alert))
        except asyncio.QueueFull:
            return "full"
        self._waiting.add(incident_id)
        INCIDENTS_QUEUED.set(len(self._waiting))
        return "queued"

    @property
    def waiting(self) -> int:
        return len(self._waiting)

    async def work(self, handler: Handler) -> None:
        """Take incidents off the queue forever. A failing investigation is logged and the
        next one starts; only cancellation stops the loop."""
        while True:
            incident_id, alert = await self._queue.get()
            self._waiting.discard(incident_id)
            INCIDENTS_QUEUED.set(len(self._waiting))
            self.running = incident_id
            try:
                await handler(incident_id, alert)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "investigation handler failed", extra={"fields": {"incident": incident_id}}
                )
            finally:
                self.running = None
                self._queue.task_done()
