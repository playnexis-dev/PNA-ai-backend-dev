import logging
from time import perf_counter
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import RedirectResponse

from app.owner.routes import router as owner_router
from app.player.routes import router as player_router
from app.arena.routes import router as arena_router
from app.booking.routes import router as booking_router
from app.dashboard.routes import router as dashboard_router
from app.notifications.routes import router as notifications_router
from app.profile.routes import router as profile_router
from app.reviews.routes import router as reviews_router
from app.auth.routes import router as auth_router
from app.admin.routes import public_router as admin_auth_router, router as admin_router
from app.admin.import_routes import router as admin_import_router
from app.admin.media_imports import router as admin_media_router
from app.site.routes import router as site_router
from app.cron.routes import router as cron_router
from app.core.config import settings
from app.core.supabase import get_supabase_client

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)

app = FastAPI(
    title="PlayNexis API",
)

app.add_middleware(GZipMiddleware, minimum_size=1000)

request_logger = logging.getLogger("app.performance")


@app.middleware("http")
async def request_timing(request: Request, call_next):
    started = perf_counter()
    response = await call_next(request)
    duration_ms = (perf_counter() - started) * 1000
    response.headers["Server-Timing"] = f"app;dur={duration_ms:.1f}"
    request_logger.info(
        "request method=%s path=%s status=%s duration_ms=%.1f",
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
    )
    return response

frontend_url = settings.FRONTEND_URL.rstrip("/")

allowed_origins = [
    frontend_url,
    "https://playnexis.vercel.app",
    "https://playnexis.in",
    "https://www.playnexis.in",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(set(allowed_origins)),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(owner_router)
app.include_router(player_router)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(admin_import_router)
app.include_router(admin_media_router)
app.include_router(admin_auth_router)
app.include_router(profile_router)
app.include_router(arena_router)
app.include_router(booking_router)
app.include_router(dashboard_router)
app.include_router(notifications_router)
app.include_router(reviews_router)
app.include_router(site_router)
app.include_router(cron_router)


@app.get("/")
async def root(
    error: str | None = Query(default=None),
    error_code: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
):
    if error or error_code or error_description:
        params = urlencode({
            "error": error_description or error_code or error or "Google login failed",
        })
        return RedirectResponse(f"{frontend_url}/auth/callback?{params}")

    return {
        "message": "PlayNexis Backend Running"
    }


@app.get("/health/live")
def health_live(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready(response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        get_supabase_client().table("arenas").select("id").limit(1).execute()
    except Exception as exc:
        request_logger.warning("Readiness check failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Database is unavailable") from exc
    return {"status": "ready"}
