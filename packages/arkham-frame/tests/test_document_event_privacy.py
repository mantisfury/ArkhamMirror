"""Tenant document events must not reach shared history or generic collectors."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from arkham_frame.api.events import router

from arkham_frame.services.events import EventBus


@pytest.mark.asyncio
async def test_document_events_only_reach_explicit_document_subscribers():
    bus = EventBus()
    private = []
    general = []
    provenance = []
    await bus.subscribe("*", general.append)
    await bus.subscribe("*.*.created", provenance.append)
    for name in ("reports", "letters", "packets", "templates"):
        await bus.subscribe(f"{name}.*", private.append)
        await bus.emit(f"{name}.record.created", {"name": "Private title"}, name + "-shard")
    # Checks both source aliases and the namespace when either alone identifies
    # a document event. A future event naming change must not publish its payload.
    await bus.emit("other.record.created", {"name": "Private title"}, "reports")
    await bus.emit("other.record.created", {"name": "Private title"}, "templates-shard")
    await bus.emit("letters.record.created", {"name": "Private title"}, "other")
    assert len(private) == 5
    assert all(e["payload"]["name"] == "Private title" for e in private)
    assert general == provenance == []
    assert bus.get_events() == bus.get_event_types() == bus.get_event_sources() == []
    assert bus.get_event_count() == 0
    await bus.emit("frame.record.created", {"name": "Public record"}, "frame")
    assert len(general) == len(provenance) == 1
    assert bus.get_events()[0].sequence == 1
    assert bus.get_event_types() == ["frame.record.created"]
    assert bus.get_event_sources() == ["frame"]
    assert bus.get_event_count() == 1



def test_http_publishers_cannot_impersonate_document_shards(monkeypatch):
    from arkham_frame import main

    bus = EventBus()
    monkeypatch.setattr(main, "get_frame", lambda: SimpleNamespace(events=bus))
    app = FastAPI()
    app.include_router(router, prefix="/api/events")
    with TestClient(app) as client:
        for name in ("reports", "letters", "packets", "templates"):
            for event_type, source in [(f"{name}.record.created", "api"),
                                       ("other.created", name), ("other.created", name + "-shard"),
                                       (f"{name.upper()}.record.created", "api")]:
                response = client.post("/api/events/emit", json={
                    "event_type": event_type, "source": source, "payload": {"title": "Untrusted"}
                })
                assert response.status_code == 403, (event_type, source)
        assert client.get("/api/events/").json()["count"] == 0
        assert client.post("/api/events/emit", json={
            "event_type": "other.example", "source": "api", "payload": {}
        }).status_code == 200
        assert client.get("/api/events/").json()["events"][0]["event_type"] == "other.example"
