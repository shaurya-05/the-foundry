from dotenv import load_dotenv
load_dotenv(override=True)

import os
import time
import uuid
import sentry_sdk
from datetime import datetime, timezone
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
from app.db.postgres import get_pool, close_pool
from app.db.redis import get_redis, close_redis
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import structlog
import asyncio, json

# ─── Environment ──────────────────────────────────────────────────────────────
ENVIRONMENT = os.getenv("ENVIRONMENT", "development")
IS_PROD = ENVIRONMENT == "production"

# ─── Sentry (set SENTRY_DSN env var to enable) ──────────────────────────────
_sentry_dsn = os.getenv("SENTRY_DSN")
if _sentry_dsn:
    sentry_sdk.init(
        dsn=_sentry_dsn,
        traces_sample_rate=0.1 if IS_PROD else 0.5,
        environment=ENVIRONMENT,
    )

# ─── Structured logging ─────────────────────────────────────────────────────
structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        # JSON everywhere by default. The brief asks for structured logs, not
        # prose, and a dev environment that renders differently from production
        # is one where the field you need is missing exactly when you go
        # looking for it. LOG_CONSOLE=1 opts back into the human renderer for
        # local work.
        structlog.dev.ConsoleRenderer() if os.getenv("LOG_CONSOLE") == "1"
        else structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(20),  # INFO+
    context_class=dict,
    logger_factory=structlog.PrintLoggerFactory(),
)
log = structlog.get_logger()

# ─── Rate limiter ────────────────────────────────────────────────────────────
def _get_real_ip(request: Request) -> str:
    """Extract real client IP, respecting X-Forwarded-For behind proxies."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)

limiter = Limiter(key_func=_get_real_ip, default_limits=["200/minute"])

# Build allowed origins from env
_origins_env = os.getenv("ALLOWED_ORIGINS", "")
ALLOWED_ORIGINS = [o.strip() for o in _origins_env.split(",") if o.strip()] or [
    "http://localhost:3000",
    "http://localhost:3001",
]
# Vercel builds a preview deployment for every branch pushed (e.g.
# the-foundry-git-<branch>-shaurya-05s-projects.vercel.app), so a static
# ALLOWED_ORIGINS list would need a manual edit + backend restart per branch.
# This regex covers this project's preview/production URLs generically.
ALLOWED_ORIGIN_REGEX = os.getenv(
    "ALLOWED_ORIGIN_REGEX", r"^https://the-foundry-[a-z0-9-]+\.vercel\.app$"
)

from app.routers import (
    knowledge, projects, tasks, agents,
    copilot, context, notifications, command, launchpad,
    blueprint, workspace, auth, subscription, analytics,
    oauth, webhooks, agent, ventures, billing, admin,
    watches, cloud_sync, access, observability, brief, jobs,
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    await get_pool()
    # Redis is optional on the desktop build (CACHE_BACKEND=memory). Creating
    # the client is lazy and cheap, but skip the connect attempt entirely so
    # startup doesn't depend on a Redis server when memory cache is selected.
    _cache_backend = os.getenv("CACHE_BACKEND", "redis").lower()
    if _cache_backend not in ("memory", "mem", "local", "inprocess"):
        await get_redis()
    else:
        log.info("redis_skipped", reason="CACHE_BACKEND=memory")
    _graph_backend = os.getenv("GRAPH_BACKEND", "neo4j").lower()
    if _graph_backend in ("none", "off", "disabled", "0", "false"):
        log.info("neo4j_skipped", reason="GRAPH_BACKEND=none")
    else:
        try:
            from app.db.neo4j import init_graph
            await init_graph()
        except Exception as e:
            log.warning("neo4j_init_failed", error=str(e))
    # Load MODEL_REGISTRY from the database (P1.5.c). If the migration
    # hasn't been applied yet, the loader silently keeps the hard-coded
    # fallback registry so the app still boots.
    try:
        from app.services.model_gateway import load_registry as load_registry_from_db
        await load_registry_from_db()
    except Exception as e:
        log.warning("model_registry_load_failed", error=str(e))
    # Agent tool registration (Phase 3). Importing a tool module registers
    # it into TOOL_REGISTRY as a side effect -- see agent_tools.py's
    # module docstring. No agent loop calls these yet (Stage 4, not built);
    # this just keeps the registry populated in the real running app.
    try:
        from app.services import (  # noqa: F401
            agent_tools,
            memory_tool,
            file_access_tool,
            web_search_tool,
            system_files_tool,
            watch_tool,
            brief_tool,
            workspace_tool,
        )
        # Phase 6c: allowlisted system actions — OFF by default everywhere
        # except the desktop sidecar (ENABLE_SYSTEM_ACTIONS=1 via env.js).
        # Never set this in docker-compose*.yml.
        _sys_actions = os.getenv("ENABLE_SYSTEM_ACTIONS", "0").lower()
        if _sys_actions not in ("0", "false", "no", "off", ""):
            from app.services import system_action_tool  # noqa: F401
            system_action_tool.register_system_action_tool()
            log.info("system_action_tool_enabled")
        else:
            log.info("system_action_tool_skipped", reason="ENABLE_SYSTEM_ACTIONS off")
        log.info("agent_tools_registered", tools=list(agent_tools.TOOL_REGISTRY.keys()))
    except Exception as e:
        log.warning("agent_tools_registration_failed", error=str(e))

    # Phase 6b: proactive watch loop. Zero watches ⇒ cheap no-op SELECTs.
    from app.services.watch_service import watch_loop as _watch_loop
    watch_stop = asyncio.Event()
    watch_task = asyncio.create_task(_watch_loop(watch_stop))

    # Phase 7d: optional cloud sync loop (push then pull per linked workspace).
    # Idle when CLOUD_SYNC_ENABLED is off — never set that in docker-compose.
    from app.services.cloud_sync_runner import cloud_sync_loop as _cloud_sync_loop
    cloud_sync_stop = asyncio.Event()
    cloud_sync_task = asyncio.create_task(_cloud_sync_loop(cloud_sync_stop))

    log.info("startup_complete", origins=ALLOWED_ORIGINS, environment=ENVIRONMENT)
    yield

    cloud_sync_stop.set()
    cloud_sync_task.cancel()
    try:
        await cloud_sync_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass

    watch_stop.set()
    watch_task.cancel()
    try:
        await watch_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass

    await close_pool()
    if _cache_backend not in ("memory", "mem", "local", "inprocess"):
        await close_redis()
    if _graph_backend not in ("none", "off", "disabled", "0", "false"):
        try:
            from app.db.neo4j import close_driver
            await close_driver()
        except Exception:
            pass


app = FastAPI(
    title="THE FOUNDRY API",
    description="Venture stack for operators running more than one thing — by h3ros",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/api/docs" if not IS_PROD else None,       # Disable Swagger in prod
    redoc_url="/api/redoc" if not IS_PROD else None,      # Disable ReDoc in prod
    openapi_url="/api/openapi.json" if not IS_PROD else None,
)

# ─── Middleware ───────────────────────────────────────────────────────────────
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-Trace-Id"],
    # Without expose_headers the browser cannot READ X-Trace-Id off a
    # response, so the frontend could never echo it back to continue a
    # trace. Allowing the request header alone is only half the round trip.
    expose_headers=["X-Request-ID", "X-Trace-Id"],
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """Add security headers to all responses."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Decouple browsing contexts (prevents window.opener attacks) and prevent
    # other origins from embedding our responses as resources.
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=(), interest-cohort=()"
    # SSE responses get `no-transform` added -- the standard HTTP
    # directive (RFC 7234 §5.2.2.4) telling compliant intermediaries
    # (Cloudflare included) not to recompress/transform the response.
    # Found while chasing a Cloudflare Tunnel SSE-buffering bug: a real
    # browser's default Accept-Encoding causes Cloudflare's edge to gzip
    # these responses, and gzip needs to buffer enough to fill a block
    # before it can flush -- a real contributing factor even though it
    # wasn't the sole cause (the same buffering reproduced with no
    # Accept-Encoding sent at all, i.e. no compression in play). Scoped
    # to text/event-stream only -- every other response keeps the plain
    # no-store it always had.
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        response.headers["Cache-Control"] = "no-store, no-transform"
    else:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def trace_middleware(request: Request, call_next):
    """Start (or continue) one trace per request.

    An inbound `X-Trace-Id` is honoured so a caller that already has a trace —
    the frontend continuing a conversation, or another service once Stage 4
    splits them — extends it rather than starting a disconnected one. Anything
    else gets a fresh trace.

    `org_id` and `actor_id` are not known here: authentication happens inside
    the route. `require_auth` enriches the same context once it has decoded the
    token, so lines emitted before auth carry nulls, which is accurate rather
    than absent.
    """
    from app.services import tracing

    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())[:8]
    inbound = request.headers.get("X-Trace-Id")
    try:
        # Only honour a well-formed UUID. A malformed or hostile header should
        # start a clean trace, not poison the store with junk trace ids.
        trace_id = str(uuid.UUID(inbound)) if inbound else None
    except (ValueError, AttributeError, TypeError):
        trace_id = None

    tracing.clear_context()
    trace_id = tracing.bind_context(trace_id=trace_id, service=tracing.SERVICE_API)
    structlog.contextvars.bind_contextvars(request_id=request_id)

    start = time.perf_counter()
    response = await call_next(request)
    duration_ms = round((time.perf_counter() - start) * 1000, 2)

    response.headers["X-Request-ID"] = request_id
    response.headers["X-Trace-Id"] = trace_id

    if request.url.path != "/health":  # Don't log health checks
        # Starlette runs call_next in a child task, so contextvars bound by
        # require_auth inside the route do NOT propagate back out here. The
        # identity is read off request.state instead, which require_auth sets
        # explicitly. Binding alone looked like it worked and produced request
        # lines with no org_id or actor_id on them at all.
        log.info(
            "request",
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            duration_ms=duration_ms,
            client=request.client.host if request.client else "unknown",
            org_id=getattr(request.state, "org_id", None),
            actor_id=getattr(request.state, "actor_id", None),
        )
    return response


# ─── Standardized error handler ──────────────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    log.error("unhandled_error", path=request.url.path, error=str(exc))
    if _sentry_dsn:
        sentry_sdk.capture_exception(exc)
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "detail": "An unexpected error occurred"},
    )


# Register all routers
app.include_router(knowledge.router)
app.include_router(projects.router)
app.include_router(tasks.router)
app.include_router(agents.router)
app.include_router(copilot.router)
app.include_router(context.router)
app.include_router(notifications.router)
app.include_router(command.router)
app.include_router(launchpad.router)
app.include_router(blueprint.router)
app.include_router(workspace.router)
app.include_router(auth.router)
app.include_router(subscription.router)
app.include_router(analytics.router)
app.include_router(oauth.router)
app.include_router(webhooks.router)
app.include_router(agent.router)
app.include_router(ventures.router)
app.include_router(billing.router, prefix="/api")
app.include_router(admin.router)
app.include_router(watches.router)
app.include_router(cloud_sync.router)
app.include_router(brief.router)
app.include_router(jobs.router)
app.include_router(access.router)
app.include_router(access.audit_router)
app.include_router(observability.router)


# ─── Health check (deep) ─────────────────────────────────────────────────────

@app.get("/api/debug/origins")
async def debug_origins():
    return {"allowed_origins": ALLOWED_ORIGINS}

@app.get("/health")
async def health():
    checks = {"api": "ok"}
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        checks["postgres" if os.getenv("DATABASE_BACKEND", "postgres") != "sqlite" else "database"] = "ok"
    except Exception as e:
        checks["database"] = f"error: {e}"

    _cache_backend = os.getenv("CACHE_BACKEND", "redis").lower()
    if _cache_backend in ("memory", "mem", "local", "inprocess"):
        checks["redis"] = "skipped:memory"
    else:
        try:
            redis = await get_redis()
            await redis.ping()
            checks["redis"] = "ok"
        except Exception as e:
            checks["redis"] = f"error: {e}"

    _graph_backend = os.getenv("GRAPH_BACKEND", "neo4j").lower()
    if _graph_backend in ("none", "off", "disabled", "0", "false"):
        checks["neo4j"] = "skipped:disabled"
    else:
        try:
            from app.db.neo4j import get_driver
            driver = await get_driver()
            async with driver.session() as session:
                await session.run("RETURN 1")
            checks["neo4j"] = "ok"
        except Exception as e:
            checks["neo4j"] = f"error: {e}"

    # Desktop skips redis/neo4j intentionally — those "skipped:*" counts as healthy.
    def _ok(v: str) -> bool:
        return v == "ok" or v.startswith("skipped:")

    all_ok = all(_ok(v) for v in checks.values())
    status_code = 200 if all_ok else 503
    return JSONResponse(
        status_code=status_code,
        content={"status": "ok" if all_ok else "degraded", "checks": checks},
    )


@app.get("/api/health")
async def api_health():
    return {
        "status": "ok",
        "version": app.version,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ─── WebSocket auth helper ───────────────────────────────────────────────────
from app.services.identity import decode_token
from jose import JWTError


async def _ws_authenticate(websocket: WebSocket) -> dict | None:
    """Authenticate WebSocket via query param ?token=xxx. Returns payload or None."""
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=4001, reason="Missing token")
        return None
    try:
        return decode_token(token, expected_type="access")
    except JWTError:
        await websocket.close(code=4001, reason="Invalid or expired token")
        return None


# ─── WebSocket: Pipeline streaming ───────────────────────────────────────────
class ConnectionManager:
    def __init__(self):
        self.connections: dict[str, WebSocket] = {}

    async def connect(self, run_id: str, ws: WebSocket):
        await ws.accept()
        self.connections[run_id] = ws

    def disconnect(self, run_id: str):
        self.connections.pop(run_id, None)

    async def send(self, run_id: str, data: dict):
        ws = self.connections.get(run_id)
        if ws:
            try:
                await ws.send_json(data)
            except Exception:
                self.disconnect(run_id)

manager = ConnectionManager()

@app.websocket("/ws/pipeline/{run_id}")
async def ws_pipeline(websocket: WebSocket, run_id: str):
    payload = await _ws_authenticate(websocket)
    if not payload:
        return
    await manager.connect(run_id, websocket)
    redis = await get_redis()
    try:
        pubsub = redis.pubsub()
        await pubsub.subscribe(f"pipeline:{run_id}")
        async for message in pubsub.listen():
            if message["type"] == "message":
                try:
                    data = json.loads(message["data"])
                    await websocket.send_json(data)
                    if data.get("type") == "pipeline_complete":
                        break
                except Exception:
                    pass
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(run_id)

class BlueprintConnectionManager:
    """Manages WebSocket connections for live Blueprint canvas collaboration."""

    def __init__(self):
        self.rooms: dict[str, set[WebSocket]] = {}

    async def connect(self, workspace_id: str, ws: WebSocket):
        await ws.accept()
        self.rooms.setdefault(workspace_id, set()).add(ws)

    def disconnect(self, workspace_id: str, ws: WebSocket):
        room = self.rooms.get(workspace_id, set())
        room.discard(ws)
        if not room:
            self.rooms.pop(workspace_id, None)

    async def broadcast(self, workspace_id: str, data: dict, exclude: WebSocket | None = None):
        room = self.rooms.get(workspace_id, set())
        dead = set()
        for ws in room:
            if ws is exclude:
                continue
            try:
                await ws.send_json(data)
            except Exception:
                dead.add(ws)
        for ws in dead:
            room.discard(ws)

    def presence(self, workspace_id: str) -> int:
        return len(self.rooms.get(workspace_id, set()))


blueprint_manager = BlueprintConnectionManager()


@app.websocket("/ws/blueprint/{workspace_id}")
async def ws_blueprint(websocket: WebSocket, workspace_id: str):
    payload = await _ws_authenticate(websocket)
    if not payload:
        return
    # Verify user belongs to this workspace
    if payload.get("workspace_id") != workspace_id:
        await websocket.close(code=4003, reason="Workspace mismatch")
        return

    await blueprint_manager.connect(workspace_id, websocket)
    redis = await get_redis()
    pubsub = redis.pubsub()
    await pubsub.subscribe(f"blueprint:{workspace_id}")

    await blueprint_manager.broadcast(workspace_id, {
        "type": "presence",
        "count": blueprint_manager.presence(workspace_id),
    })

    async def redis_listener():
        async for message in pubsub.listen():
            if message["type"] == "message":
                try:
                    data = json.loads(message["data"])
                    await blueprint_manager.broadcast(workspace_id, data)
                except Exception:
                    pass

    listener_task = asyncio.create_task(redis_listener())

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                op = json.loads(raw)
                await blueprint_manager.broadcast(workspace_id, op, exclude=websocket)
                await redis.publish(f"blueprint:{workspace_id}", raw)
            except Exception:
                pass
    except WebSocketDisconnect:
        pass
    finally:
        listener_task.cancel()
        blueprint_manager.disconnect(workspace_id, websocket)
        await blueprint_manager.broadcast(workspace_id, {
            "type": "presence",
            "count": blueprint_manager.presence(workspace_id),
        })


@app.websocket("/ws/notifications")
async def ws_notifications(websocket: WebSocket):
    payload = await _ws_authenticate(websocket)
    if not payload:
        return
    user_id = payload["sub"]
    await websocket.accept()
    redis = await get_redis()
    try:
        pubsub = redis.pubsub()
        await pubsub.subscribe(f"notifications:{user_id}")
        async for message in pubsub.listen():
            if message["type"] == "message":
                try:
                    await websocket.send_text(message["data"])
                except Exception:
                    break
    except WebSocketDisconnect:
        pass
