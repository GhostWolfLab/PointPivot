"""PointPivot 合约AI量化系统 - Main Application."""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from app.config import BASE_DIR, get_login_password, get_session_secret
from app.engine import start_scheduler, stop_scheduler
from app.models import init_db
from app.routers import (
    backtest, pages, prompt_templates, reports, risk, strategies, strategy_docs, system, trading,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

SESSION_COOKIE = "pp_session"


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing database...")
    init_db()

    # Ensure a password exists before the first request can arrive.
    get_login_password()

    logger.info("Syncing strategy documents...")
    try:
        from app.config import get_strategies_dir
        from app.models import SessionLocal
        from app.strategy_docs import sync_index

        db = SessionLocal()
        try:
            result = sync_index(db, get_strategies_dir())
            logger.info(
                "Strategy index: %d created, %d updated, %d orphaned, %d errors",
                len(result.created), len(result.updated),
                len(result.orphaned), len(result.errors),
            )
        finally:
            db.close()
    except Exception as e:
        logger.error("Strategy index sync failed: %s", e, exc_info=True)

    logger.info("Starting scheduler...")
    start_scheduler()

    # Optional auto-pull of new documents from GitHub (opt-in in settings).
    try:
        from app.github_sync import sync_on_start_if_enabled
        sync_on_start_if_enabled()
    except Exception as e:
        logger.warning("Startup GitHub sync skipped: %s", e)

    logger.info("System ready")
    yield

    logger.info("Stopping scheduler...")
    stop_scheduler()


app = FastAPI(
    title="PointPivot 合约AI量化系统",
    version="2.0.0",
    lifespan=lifespan,
)


class AuthRequiredMiddleware(BaseHTTPMiddleware):
    """Reject unauthenticated requests; page hits get redirected to /login."""

    PUBLIC_EXACT = {"/login", "/logout", "/api/health"}
    PUBLIC_PREFIXES = ("/static/",)

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        if path in self.PUBLIC_EXACT or path.startswith(self.PUBLIC_PREFIXES):
            return await call_next(request)

        if request.session.get("user"):
            return await call_next(request)

        if path.startswith("/api/"):
            return JSONResponse({"detail": "未登录或登录已失效"}, status_code=401)

        next_path = request.url.path
        if request.url.query:
            next_path += f"?{request.url.query}"
        return RedirectResponse(url=f"/login?next={next_path}", status_code=303)


app.add_middleware(AuthRequiredMiddleware)

app.add_middleware(
    SessionMiddleware,
    secret_key=get_session_secret(),
    session_cookie=SESSION_COOKIE,
    same_site="lax",
    https_only=False,
    max_age=60 * 60 * 24 * 7,
)

# Third-party front-end assets are vendored so the UI works fully offline.
# The folder lives next to `static/` so `app.css` keeps a single `/static` root;
# mounting it first makes `/static/vendor/...` win over the broader `/static`.
app.mount(
    "/static/vendor",
    StaticFiles(directory=os.path.join(BASE_DIR, "vendor")),
    name="vendor",
)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")

app.include_router(strategies.router)
app.include_router(strategy_docs.router)
app.include_router(trading.router)
app.include_router(reports.router)
app.include_router(risk.router)
app.include_router(backtest.router)
app.include_router(system.router)
app.include_router(prompt_templates.router)
app.include_router(pages.router)


@app.get("/api/health")
def health_check():
    return {"status": "ok", "version": "2.0.0"}
