import hashlib
import math
from datetime import UTC, datetime
from typing import Any

from .state import Alert

WINDOW_MARGIN_MINUTES = 5
MIN_WINDOW_MINUTES = 5


def alert_from_group(firing: list[dict[str, Any]]) -> Alert:
    """One incident per group of firing alerts. When a failure cascades, every service in
    the chain fires the same alert; investigating each would repeat the same work on the
    GPU. The incident is named after the alert that fired first, which is often closest to
    where the problem started, and lists the others.

    Takes Alertmanager webhook alerts (startsAt) or Prometheus API alerts (activeAt)."""
    first = min(firing, key=_started)
    labels = first.get("labels", {})
    service = service_of(first)
    summary = first.get("annotations", {}).get("summary", "")
    others = sorted({service_of(a) for a in firing} - {service})
    if others:
        summary = f"{summary} Also firing on: {', '.join(others)}.".strip()
    return Alert(
        name=labels.get("alertname", "unknown"),
        service=service,
        severity=labels.get("severity", "page"),
        summary=summary,
        labels=labels,
        starts_at=_started(first),
    )


def _started(a: dict[str, Any]) -> str:
    return str(a.get("startsAt") or a.get("activeAt") or "")


def service_of(a: dict[str, Any]) -> str:
    labels = a.get("labels", {})
    return str(labels.get("service") or labels.get("instance", "unknown").split(":")[0])


def incident_id_for(group_key: str | None, alert: Alert) -> str:
    """Stable while the group keeps firing, so Alertmanager's repeats are recognised; new
    when it fires again after resolving, because the first alert then has a new start."""
    key = f"{group_key or alert.name}|{alert.service}|{alert.starts_at}"
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def window_minutes(alert: Alert, max_minutes: int, now: datetime | None = None) -> int:
    """How far back agents look: from a few minutes before the alert started, so older,
    unrelated errors stay out of the counts. Falls back to max_minutes without a start."""
    try:
        started = datetime.fromisoformat(alert.starts_at.replace("Z", "+00:00"))
    except ValueError:
        return max_minutes
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    elapsed = ((now or datetime.now(UTC)) - started).total_seconds() / 60
    wanted = math.ceil(max(elapsed, 0) + WINDOW_MARGIN_MINUTES)
    return max(MIN_WINDOW_MINUTES, min(wanted, max_minutes))
