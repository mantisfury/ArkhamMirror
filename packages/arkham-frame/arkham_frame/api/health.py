"""
Health check endpoints.
"""

from .. import __version__
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from typing import Dict, Any

router = APIRouter()


@router.get("/")
async def root(request: Request):
    """Root endpoint - serves Shell UI in production, API info otherwise."""
    shell_mount = getattr(request.app.state, "shell_mount", None)
    if shell_mount is not None:
        return await shell_mount.app.get_response("index.html", request.scope)

    # Default API response
    return JSONResponse({"message": "ArkhamFrame API", "version": __version__})


@router.get("/health")
@router.get("/api/health")
async def health_check() -> Dict[str, Any]:
    """Health check endpoint (available at /health and /api/health)."""
    # The lifespan finishes startup before the server accepts connections.
    # Detailed state includes private project information; it has its own API.
    return {"status": "healthy"}


@router.get("/api/status")
async def api_status() -> Dict[str, Any]:
    """Get detailed API status."""
    from ..main import get_frame

    frame = get_frame()

    services = {}

    # Connection strings can contain passwords, tokens and client TLS settings.
    # The status screen only needs service availability.
    services["database"] = {"available": bool(frame.db)}

    # Vector store status
    if frame.vectors:
        services["vectors"] = {
            "available": frame.vectors.is_available(),
        }
    else:
        services["vectors"] = {"available": False}

    # LLM status
    if frame.llm:
        services["llm"] = {
            "available": frame.llm.is_available(),
        }
    else:
        services["llm"] = {"available": False}

    # Workers status
    if frame.workers:
        services["workers"] = {
            "available": frame.workers.is_available(),
        }
    else:
        services["workers"] = {"available": False}

    return {
        "status": "ok",
        "services": services,
        "shards": list(frame.shards.keys()),
    }
