"""
ArkhamFrame FastAPI Application.

The main entry point for the Frame REST API.
"""

from . import __version__
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles
import logging

# Load .env file before anything else accesses environment variables
from dotenv import load_dotenv

# Look for .env in project root (3 levels up from this file)
_env_path = Path(__file__).parent.parent.parent.parent / ".env"
if _env_path.exists():
    load_dotenv(_env_path)
    print(f"Loaded environment from {_env_path}")

from .frame import ArkhamFrame

logger = logging.getLogger(__name__)

# Global frame instance
frame: ArkhamFrame = None


def mount_shard_router(app: FastAPI, name: str, router) -> None:
    # Keep runtime reloads under the same dependencies as startup and ahead of
    # the final UI mount. Track actual Route objects, including nested routers.
    # Raw ASGI mounts and Starlette Route objects do not run FastAPI
    # dependencies. An installed API shard must use the protected route type.
    pending = list(router.routes)
    while pending:
        route = pending.pop()
        nested = getattr(route, "original_router", None)
        if nested is not None:
            pending.extend(nested.routes)
        elif not isinstance(route, APIRoute):
            raise ValueError(f"Unsupported API route in shard {name}")
    routes = app.router.routes
    first = len(routes)
    app.include_router(router, tags=[name.capitalize()])
    added = routes[first:]
    shell_mount = getattr(app.state, "shell_mount", None)
    if shell_mount in routes:
        del routes[first:]
        index = routes.index(shell_mount)
        routes[index:index] = added
    app.state.shard_routes[name] = added
    app.openapi_schema = None


def unmount_shard_router(app: FastAPI, name: str) -> None:
    for route in app.state.shard_routes.pop(name, []):
        app.router.routes.remove(route)
    app.openapi_schema = None


async def load_shards(frame: ArkhamFrame, app: FastAPI) -> None:
    """
    Load and initialize available shards using entry points.

    Shards register themselves via pyproject.toml:
        [project.entry-points."arkham.shards"]
        dashboard = "arkham_shard_dashboard:DashboardShard"
        ingest = "arkham_shard_ingest:IngestShard"
    """
    try:
        from importlib.metadata import entry_points
    except ImportError:
        from importlib_metadata import entry_points

    # Discover shards via entry points
    eps = entry_points(group="arkham.shards")

    for ep in eps:
        shard_name = ep.name
        try:
            logger.info(f"Loading shard: {shard_name}")

            # Load the shard class
            shard_class = ep.load()

            # Instantiate (no args) and initialize with frame
            shard = shard_class()
            await shard.initialize(frame)

            # Register routes if shard has them
            router = shard.get_routes() or shard.get_api_router()

            if router:
                mount_shard_router(app, shard_name, router)

            frame.shards[shard_name] = shard
            logger.info(f"Shard loaded: {shard_name}")

        except Exception as e:
            logger.warning(f"Failed to load shard {shard_name}: {e}")
            import traceback
            traceback.print_exc()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage Frame lifecycle."""
    global frame

    # Startup
    logger.info("Starting ArkhamFrame...")
    frame = ArkhamFrame()
    await frame.initialize()

    # Initialize auth database tables
    from .auth import create_db_and_tables
    from .auth.dependencies import async_session_maker
    from .auth.audit import ensure_audit_schema
    await create_db_and_tables()
    # Create audit tables
    async with async_session_maker() as session:
        await ensure_audit_schema(session)
        await session.commit()

    # Store app reference on frame for shards to access
    frame.app = app
    app.state.shard_lock = asyncio.Lock()

    # Load shards
    await load_shards(frame, app)

    # Set up SPA static serving AFTER shards are loaded
    # This ensures shard routes have priority over the catch-all
    import os
    if os.environ.get("ARKHAM_SERVE_SHELL", "false").lower() == "true":
        setup_static_serving()

    yield

    # Shutdown shards
    for name, shard in frame.shards.items():
        try:
            unmount_shard_router(app, name)
            await shard.shutdown()
            logger.info(f"Shard {name} shut down")
        except Exception as e:
            logger.error(f"Error shutting down shard {name}: {e}")

    # Shutdown frame
    logger.info("Stopping ArkhamFrame...")
    await frame.shutdown()
    shell_mount = getattr(app.state, "shell_mount", None)
    if shell_mount in app.router.routes:
        app.router.routes.remove(shell_mount)
    app.state.shell_mount = None


def get_cors_origins() -> list[str]:
    """Get allowed CORS origins from environment or defaults."""
    origins_env = os.environ.get("CORS_ORIGINS", "")
    if origins_env:
        return [o.strip() for o in origins_env.split(",") if o.strip()]

    # Default: allow localhost for development
    return [
        "http://localhost:5173",
        "http://localhost:8100",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:8100",
    ]


SERVE_SHELL = os.environ.get("ARKHAM_SERVE_SHELL", "false").lower() == "true"

# Create FastAPI app
from .auth.access import require_api_access

app = FastAPI(
    title="ArkhamFrame",
    description="ArkhamMirror Shattered Frame - Core Infrastructure API",
    version=__version__,
    docs_url=None if SERVE_SHELL else "/docs",
    redoc_url=None if SERVE_SHELL else "/redoc",
    lifespan=lifespan,
    dependencies=[Depends(require_api_access)],
)
app.state.shard_routes = {}

# Security middleware
from .middleware import SecurityHeadersMiddleware, limiter, rate_limit_handler, TenantContextMiddleware
from .middleware.request_limits import RequestLimitsMiddleware
from slowapi.errors import RateLimitExceeded

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(TenantContextMiddleware)
app.add_middleware(RequestLimitsMiddleware)

# Rate limiting
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_handler)

# The packaged UI and API share one loopback origin. CORS is for source
# development only, where a separate frontend server is used.
if SERVE_SHELL:
    from .middleware.local_browser import LocalBrowserMiddleware
    app.add_middleware(LocalBrowserMiddleware)
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_cors_origins(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Tenant-ID"],
    )


# Include API routes
from .api import health, projects, shards, events, frame as frame_api
from .api import export, notifications, scheduler
# NOTE: templates import removed - templates shard handles /api/templates routes

# Authentication routes (must be before other protected routes)
from .auth import auth_router
app.include_router(auth_router)
from .auth.team import router as team_router
from .api.team_casework import router as team_casework_router
app.include_router(team_router)
app.include_router(team_casework_router)

app.include_router(health.router, tags=["Health"])
# NOTE: Frame's documents router removed - documents shard handles /api/documents routes
# NOTE: Frame's entities router removed - entities shard handles /api/entities routes
app.include_router(projects.router, prefix="/api/projects", tags=["Projects"])
app.include_router(shards.router, prefix="/api/shards", tags=["Shards"])
app.include_router(events.router, prefix="/api/events", tags=["Events"])
app.include_router(frame_api.router, prefix="/api/frame", tags=["Frame"])

# Output Services API routes
# NOTE: export router removed - export shard handles /api/export routes
# NOTE: templates router removed - templates shard handles /api/templates routes
app.include_router(notifications.router, prefix="/api/notifications", tags=["Notifications"])
app.include_router(scheduler.router, prefix="/api/scheduler", tags=["Scheduler"])


# Static file serving for Shell UI
# In production/Docker, Frame serves the built React app
class ShellStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        request_path = scope["path"].lstrip("/")
        if request_path == "api" or request_path.startswith("api/"):
            raise StarletteHTTPException(404)
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as error:
            if error.status_code != 404 or path.startswith("assets" + os.sep):
                raise
            # Frontend navigation always serves the fixed index inside dist.
            return await super().get_response("index.html", scope)


def setup_static_serving():
    """Set up static file serving for the Shell UI."""

    # Look for Shell dist directory
    # Try multiple paths for different deployment scenarios
    possible_paths = [
        # Docker container path
        Path("/app/frontend/dist"),
        # Development paths (relative to Frame package)
        Path(__file__).parent.parent.parent / "arkham-shard-shell" / "dist",
        Path(__file__).parent.parent.parent.parent / "arkham-shard-shell" / "dist",
        # CWD-relative paths
        Path.cwd() / "packages" / "arkham-shard-shell" / "dist",
        Path.cwd() / "arkham-shard-shell" / "dist",
        Path.cwd() / "frontend" / "dist",
    ]

    shell_dist = None
    for path in possible_paths:
        if path.exists() and (path / "index.html").exists():
            shell_dist = path
            break

    if shell_dist:
        logger.info(f"Serving Shell UI from: {shell_dist}")

        app.mount("/", ShellStaticFiles(directory=shell_dist), name="shell")
        app.state.shell_mount = app.router.routes[-1]
    else:
        logger.info("Shell UI dist not found - static serving disabled")
        logger.info("Build the Shell with 'npm run build' in arkham-shard-shell/")
        logger.info(f"Searched paths: {[str(p) for p in possible_paths]}")


def get_frame() -> ArkhamFrame:
    """Get the global Frame instance."""
    if frame is None:
        raise RuntimeError("Frame not initialized")
    return frame
