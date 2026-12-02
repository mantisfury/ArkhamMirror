"""
Event API endpoints.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Dict, Any, List, Optional

from ..auth.dependencies import require_local_installation_owner

router = APIRouter(dependencies=[Depends(require_local_installation_owner)])


class EmitEventRequest(BaseModel):
    """Request body for emitting an event."""
    event_type: str
    payload: Dict[str, Any]
    source: str = "api"


@router.get("/")
async def list_events(
    source: Optional[str] = None,
    limit: int = Query(default=50, le=500),
) -> Dict[str, Any]:
    """List recent events."""
    from ..main import get_frame

    frame = get_frame()

    if not frame.events:
        raise HTTPException(status_code=503, detail="Event service unavailable")

    events = frame.events.get_events(source=source, limit=limit)

    return {
        "events": [
            {
                "event_type": e.event_type,
                "payload": e.payload,
                "source": e.source,
                "timestamp": e.timestamp.isoformat(),
                "sequence": e.sequence,
            }
            for e in events
        ],
        "count": len(events),
    }


@router.post("/emit")
async def emit_event(request: EmitEventRequest) -> Dict[str, Any]:
    """Internal worker and shard publishers establish their identity in-process."""
    raise HTTPException(status_code=403, detail="Workflow events can only be published internally")
