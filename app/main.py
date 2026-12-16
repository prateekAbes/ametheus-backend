from app.api.v1.endpoints.webhooks import resend_inbound_webhook
import re
import time
import traceback
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.database import get_database, init_db_indexes
from app.core.rate_limit import (
    classify_rate_limit,
    rate_limiter,
    resolve_rate_limit_identity,
)
from app.core.ws import handle_ticker_websocket
from app.api.v1.api import api_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize MongoDB indexes only — NO auto-seeding on startup
    # Empty database = empty UI. Use admin panel or CLI to seed explicitly.
    try:
        db = get_database()
        await init_db_indexes(db)
    except Exception as e:
        print(f"[AMETHEUS Lifespan Warning]: {e}")

    try:
        from app.services.email_service import validate_email_configuration
        validate_email_configuration()
    except Exception as e:
        print(f"[AMETHEUS Email Startup Warning]: {e}")

    try:
        from app.services.attachment_scan_orchestrator import start_attachment_scan_orchestrator
        start_attachment_scan_orchestrator()
    except Exception as e:
        print(f"[AMETHEUS Attachment Orchestrator Warning]: {e}")

    yield

    try:
        from app.services.attachment_scan_orchestrator import stop_attachment_scan_orchestrator
        await stop_attachment_scan_orchestrator()
    except Exception:
        pass

app = FastAPI(
    title=settings.PROJECT_NAME,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None
)

# CORS Configuration
CORS_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$|^https://.*\.vercel\.app$|^https://(www\.)?ametheus\.games$"
_CORS_ORIGIN_RE = re.compile(CORS_ORIGIN_REGEX)

configured_origins = [
    str(o).strip().rstrip("/")
    for o in (
        list(settings.CORS_ORIGINS)
        if isinstance(settings.CORS_ORIGINS, list)
        else [settings.CORS_ORIGINS]
    )
    if str(o).strip()
]
for origin in [
    "https://ametheus.games",
    "https://www.ametheus.games",
    "https://ametheus-frontend.vercel.app",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]:
    if origin not in configured_origins:
        configured_origins.append(origin)


def is_allowed_cors_origin(origin: str | None) -> bool:
    if not origin:
        return False
    clean = origin.strip().rstrip("/")
    return clean in configured_origins or bool(_CORS_ORIGIN_RE.match(clean))


# Rate Limiting & Request Logging Middleware (registered BEFORE CORSMiddleware so
# Starlette executes CORSMiddleware as the outermost user middleware)
EXEMPT_PATHS = {
    "/",
    "/health",
    "/health/db",
    "/health/seed",
    "/docs",
    "/redoc",
    "/openapi.json",
    f"{settings.API_V1_STR}/openapi.json",
}


@app.middleware("http")
async def rate_limit_and_logging_middleware(request: Request, call_next):
    # Explicitly pass through WebSocket scopes untouched before any HTTP inspection/rate limiting.
    if request.scope.get("type") == "websocket":
        return await call_next(request)

    path = request.url.path

    # Security check: Block probes for .git, .env, etc.
    lower_path = path.lower()
    if "/.git" in lower_path or "/.env" in lower_path or lower_path.endswith((".git", ".env", ".yaml", ".yml")):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    rate_limit_headers: dict[str, str] = {}

    # Rate Limiting Check (exempt health, docs, openapi, OPTIONS preflight, and WebSocket paths)
    if (
        request.method != "OPTIONS"
        and path not in EXEMPT_PATHS
        and not path.startswith("/ws/")
        and not path.startswith(f"{settings.API_V1_STR}/ws/")
    ):
        identity, is_authenticated = resolve_rate_limit_identity(request)
        policy = classify_rate_limit(
            request.method,
            path,
            api_prefix=settings.API_V1_STR,
            is_authenticated=is_authenticated,
        )
        decision = rate_limiter.check(
            f"{identity}:{policy.category}",
            limit=policy.limit,
            window_seconds=policy.window_seconds,
        )
        rate_limit_headers = {
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
        }
        if not decision.allowed:
            headers = {
                **rate_limit_headers,
                "Retry-After": str(decision.retry_after_seconds),
            }
            origin = request.headers.get("origin")
            if is_allowed_cors_origin(origin):
                headers["Access-Control-Allow-Origin"] = origin.strip().rstrip("/")
                headers["Access-Control-Allow-Credentials"] = "true"
                headers["Vary"] = "Origin"
            return JSONResponse(
                status_code=429,
                headers=headers,
                content={
                    "detail": (
                        f"Too many requests. Rate limit exceeded ({decision.limit} req/min). "
                        f"Please retry in {decision.retry_after_seconds}s."
                    )
                },
            )

    # Request Logging
    start_time = time.perf_counter()
    response = await call_next(request)
    for k, v in rate_limit_headers.items():
        response.headers.setdefault(k, v)
    duration_ms = (time.perf_counter() - start_time) * 1000
    print(
        f"[AMETHEUS HTTP] {request.method} {path} -> {response.status_code} ({duration_ms:.1f}ms)")
    return response


# Register CORSMiddleware AFTER http middlewares so it wraps outermost around
# all route responses, middleware early returns, and OPTIONS preflight requests.
app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_origins,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    error_trace = traceback.format_exc()
    print(f"[AMETHEUS Error]: {error_trace}")
    headers = {}
    origin = request.headers.get("origin")
    if is_allowed_cors_origin(origin):
        headers = {
            "Access-Control-Allow-Origin": origin.strip().rstrip("/"),
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
    return JSONResponse(
        status_code=500,
        headers=headers,
        content={
            "detail": str(exc),
            "type": type(exc).__name__,
        },
    )

app.include_router(api_router, prefix=settings.API_V1_STR)

# Top-level webhook alias for Resend Inbound endpoint


@app.post("/api/webhooks/resend/inbound")
async def api_webhooks_resend_inbound_alias(request: Request):
    db = get_database()
    return await resend_inbound_webhook(request, db)


# Top-level admin prize payout & latest winners aliases (matches /api/admin/tournaments/...)
from typing import Optional as _Opt
from fastapi import Depends as _Depends, Header as _Header, Query as _Query
from app.api.v1.endpoints.admin import (
    CreateWinningPayoutPayload as _CreateWinningPayoutPayload,
    User as _AdminAliasUser,
    create_winning_payout as _create_winning_payout_handler,
    get_db as _alias_get_db,
    latest_tournament_winners as _latest_tournament_winners_handler,
    require_super_admin as _alias_require_super_admin,
)


@app.post("/api/admin/tournaments/payouts")
async def api_admin_tournaments_payouts_alias(
    payload: _CreateWinningPayoutPayload,
    idempotency_key: _Opt[str] = _Header(default=None, alias="Idempotency-Key"),
    admin_user: _AdminAliasUser = _Depends(_alias_require_super_admin),
    db= _Depends(_alias_get_db),
):
    return await _create_winning_payout_handler(
        payload=payload,
        idempotency_key=idempotency_key,
        admin_user=admin_user,
        db=db,
    )


@app.get("/api/admin/tournaments/winners/latest")
async def api_admin_tournaments_winners_latest_alias(
    limit: int = _Query(20, ge=1, le=200),
    admin_user: _AdminAliasUser = _Depends(_alias_require_super_admin),
    db= _Depends(_alias_get_db),
):
    return await _latest_tournament_winners_handler(
        limit=limit,
        admin_user=admin_user,
        db=db,
    )


from app.api.v1.endpoints import tournament_engine as _tournament_engine_ep

app.include_router(
    _tournament_engine_ep.public_router,
    prefix="/api",
    tags=["Unified Tournament Engine"],
)
app.include_router(
    _tournament_engine_ep.admin_router,
    prefix="/api",
    tags=["Admin Unified Tournament Engine"],
)


@app.get("/")
async def root():
    return {
        "engine": "AMETHEUS Tournament Engine",
        "version": "1.0.0",
        "database": "MongoDB",
        "status": "operational",
        "docs": "/docs",
    }


@app.get("/health")
async def health_check():
    return {"status": "ok", "service": "ametheus-backend", "database": "mongodb"}


@app.get("/health/db")
async def db_health():
    try:
        db = get_database()
        await db.command("ping")
        u_count = await db.users.count_documents({})
        g_count = await db.games.count_documents({})
        t_count = await db.tournaments.count_documents({})
        tm_count = await db.teams.count_documents({})
        m_count = await db.matches.count_documents({})
        return {
            "status": "connected",
            "database": "mongodb",
            "counts": {
                "users": u_count,
                "games": g_count,
                "tournaments": t_count,
                "teams": tm_count,
                "matches": m_count,
            }
        }
    except Exception as e:
        return {"status": "error", "error": str(e), "trace": traceback.format_exc()}


@app.post("/health/seed")
async def trigger_seed():
    from app.seed import populate_seed_data
    try:
        db = get_database()
        await init_db_indexes(db)
        await populate_seed_data(db)
        return {"status": "success", "message": "MongoDB seeded successfully"}
    except Exception as e:
        return {"status": "error", "error": str(e), "trace": traceback.format_exc()}


@app.websocket("/api/v1/ws/ticker")
async def websocket_api_v1_ticker(websocket: WebSocket):
    """Canonical WebSocket ticker endpoint (/api/v1/ws/ticker)."""
    await handle_ticker_websocket(websocket)


@app.websocket("/ws/ticker")
async def websocket_match_ticker(websocket: WebSocket):
    """Root-level WebSocket ticker alias (/ws/ticker); canonical route is /api/v1/ws/ticker."""
    await handle_ticker_websocket(websocket)
