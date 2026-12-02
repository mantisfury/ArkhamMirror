"""Tenant document events must not reach shared history or generic collectors."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from arkham_frame.api.events import router
from arkham_frame.auth.dependencies import require_local_installation_owner

from arkham_frame.services.events import EventBus
from arkham_frame.middleware.tenant import get_current_tenant_id, set_current_tenant_id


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



def test_even_an_installation_owner_cannot_publish_internal_events_over_http(monkeypatch):
    from arkham_frame import main

    bus = EventBus()
    monkeypatch.setattr(main, "get_frame", lambda: SimpleNamespace(events=bus))
    app = FastAPI()
    app.include_router(router, prefix="/api/events")
    app.dependency_overrides[require_local_installation_owner] = lambda: object()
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
        }).status_code == 403
        assert client.get("/api/events/").json()["events"] == []


@pytest.mark.asyncio
async def test_history_and_clear_use_the_emitting_organization():
    original = get_current_tenant_id()
    first, second = uuid4(), uuid4()
    bus = EventBus()
    try:
        for tenant, name in [(first, "first"), (second, "second"), (None, "system")]:
            set_current_tenant_id(tenant)
            await bus.emit(f"{name}.completed", {"case": name}, name)
        set_current_tenant_id(first)
        assert [e.payload for e in bus.get_events()] == [{"case": "first"}]
        assert bus.get_event_types() == ["first.completed"]
        assert bus.get_event_sources() == ["first"]
        assert bus.get_event_count() == bus.clear_history() == 1
        assert bus.get_events() == []
        set_current_tenant_id(second)
        assert bus.get_event_sources() == ["second"]
        set_current_tenant_id(None)
        assert bus.get_event_sources() == ["system"]
    finally:
        set_current_tenant_id(original)
