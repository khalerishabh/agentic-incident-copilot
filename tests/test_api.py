from fastapi.testclient import TestClient

from copilot import api
from copilot.incident_queue import IncidentQueue


def _client() -> TestClient:
    return TestClient(api.app)


def test_healthz_does_not_need_database():
    client = _client()
    assert client.get("/healthz").json() == {"status": "ok"}


def test_metrics_exposes_copilot_counters():
    body = _client().get("/metrics").text
    assert "copilot_incidents_total" in body
    assert "copilot_approvals_total" in body


class _Snapshot:
    def __init__(self, values: dict) -> None:
        self.values = values


class _Graph:
    def __init__(self, known: set[str] | None = None) -> None:
        self.known = known or set()

    async def aget_state(self, cfg: dict) -> _Snapshot:
        incident = cfg["configurable"]["thread_id"]
        return _Snapshot({"incident_id": incident} if incident in self.known else {})


def _firing(service: str, starts_at: str) -> dict:
    return {
        "status": "firing",
        "labels": {"alertname": "HighErrorRate", "service": service, "severity": "page"},
        "annotations": {"summary": f"5xx rate above 5% on {service}"},
        "startsAt": starts_at,
        "fingerprint": f"fp-{service}",
    }


PAYLOAD = {
    "groupKey": '{}:{alertname="HighErrorRate"}',
    "alerts": [
        _firing("gateway", "2026-12-15T20:11:10Z"),
        _firing("payments", "2026-12-15T20:10:40Z"),
        _firing("orders", "2026-12-15T20:11:00Z"),
        {**_firing("inventory", "2026-12-15T19:00:00Z"), "status": "resolved"},
    ],
}


def _client_with(graph: _Graph, max_pending: int = 5) -> TestClient:
    api.app.state.graph = graph
    api.app.state.queue = IncidentQueue(max_pending)
    return _client()


def test_a_cascade_of_alerts_becomes_one_incident_named_after_the_first():
    client = _client_with(_Graph())
    body = client.post("/alerts", json=PAYLOAD).json()
    assert len(body["queued"]) == 1 and body["skipped"] == []
    queue = api.app.state.queue
    _, alert = queue._queue.get_nowait()
    assert alert.service == "payments"
    assert alert.summary.endswith("Also firing on: gateway, orders.")
    assert client.get("/queue").json() == {"running": None, "waiting": 1}


def test_alertmanager_repeats_are_not_investigated_twice():
    client = _client_with(_Graph())
    first = client.post("/alerts", json=PAYLOAD).json()
    again = client.post("/alerts", json=PAYLOAD).json()
    assert again["queued"] == []
    assert again["skipped"] == [{"incident_id": first["queued"][0], "reason": "duplicate"}]


def test_an_incident_already_investigated_is_skipped():
    client = _client_with(_Graph())
    incident = client.post("/alerts", json=PAYLOAD).json()["queued"][0]
    client = _client_with(_Graph(known={incident}))
    body = client.post("/alerts", json=PAYLOAD).json()
    assert body["skipped"] == [{"incident_id": incident, "reason": "known"}]


def test_firing_again_after_resolving_is_a_new_incident():
    client = _client_with(_Graph())
    first = client.post("/alerts", json=PAYLOAD).json()["queued"][0]
    later = {
        **PAYLOAD,
        "alerts": [_firing("payments", "2026-12-15T23:00:00Z")],
    }
    second = client.post("/alerts", json=later).json()["queued"][0]
    assert second != first


def test_resolved_only_notifications_start_nothing():
    client = _client_with(_Graph())
    body = client.post("/alerts", json={"alerts": [{**_firing("a", "x"), "status": "resolved"}]})
    assert body.json() == {"queued": [], "skipped": []}
