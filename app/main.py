import asyncio
import contextlib
import logging
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import assistant, auth, backup, mail, monitor, ops, seed, sla, tickets, triage, weekly
from .config import get_settings
from .db import SessionLocal
from .routes import admin, desk, kbroutes, projects, public, rockyroutes
from .templating import render

log = logging.getLogger("tickettaker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def run_migrations() -> None:
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(cfg, "head")


def housekeeping(minute: int = 0) -> None:
    """One pass of the background work: SLA warnings/breaches, mail, auto-close."""
    with SessionLocal() as db:
        for s, event in sla.tick(db):
            tickets.notify_sla(db, s, event)
            tickets.log(db, None, f"{s.name}: {'75% of the time used' if event == 'warn' else 'breached'}",
                        ticket=s.ticket)
        db.commit()
        if minute % 10 == 0:
            n = tickets.auto_close(db)
            if n:
                log.info("Auto-closed %d resolved ticket(s)", n)
            db.commit()
        mail.send_due(db)
    monitor.tick()  # Rocky's nightly check (starts its own thread when due)
    weekly.tick()  # and the weekly deep check


def triage_pass() -> None:
    with SessionLocal() as db:
        triage.process_pending(db)
        triage.release_stale(db)
        assistant.process_pending(db)


async def _triage_loop():
    """Separate from the 30 s housekeeping loop so a new ticket is triaged within seconds."""
    await asyncio.sleep(5)
    while True:
        try:
            await asyncio.to_thread(triage_pass)
        except Exception:
            log.exception("Triage pass failed")
        await asyncio.sleep(5)


async def _worker():
    await asyncio.sleep(3)
    minute = 0
    while True:
        try:
            await asyncio.to_thread(housekeeping, minute)
        except Exception:
            log.exception("Background pass failed")
        minute += 1
        await asyncio.sleep(30)


async def _backup_loop():
    while True:
        await asyncio.sleep(backup.seconds_until_next())
        try:
            await asyncio.to_thread(backup.run_backup)
        except Exception:
            log.exception("Scheduled backup failed")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    run_migrations()
    with SessionLocal() as db:
        seed.run(db)
        ops.recover_interrupted(db)
    if s.dev_mode:
        log.warning("DEV_MODE is on: sign-in is bypassed. Never expose this instance.")
    if not s.mail_enabled:
        log.warning("SMTP_HOST is not set: notifications are recorded in the outbox but not sent.")
    log.info("Serving at %s", s.base_url)
    tasks = [asyncio.create_task(_worker())] if s.background_jobs else []
    if s.background_jobs and s.ai_configured:
        tasks.append(asyncio.create_task(_triage_loop()))
    if s.background_jobs and s.is_sqlite and s.backup_keep > 0:
        tasks.append(asyncio.create_task(_backup_loop()))
    yield
    for t in tasks:
        t.cancel()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title=s.app_name, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=s.secret_key, session_cookie="tt_session",
                       max_age=60 * 60 * 24 * 14, same_site="lax", https_only=s.secure_cookies)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    for r in (auth.router, public.router, kbroutes.router, desk.router, projects.router, rockyroutes.router,
              admin.router):
        app.include_router(r)

    @app.exception_handler(auth.LoginRequired)
    async def _login_required(request: Request, exc):
        if request.url.path.startswith("/api/") or request.method != "GET":
            return JSONResponse({"error": "sign-in required"}, status_code=401)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(nxt, safe='/')}", status_code=303)

    @app.exception_handler(auth.ReauthRequired)
    async def _reauth(request: Request, exc):
        # Daily re-check of the sign-in (silent while the provider remembers them), on signed-in pages only.
        if auth.wants_json(request):
            return JSONResponse({"error": "Your sign-in needs a refresh. Reload the page to keep going."},
                                status_code=401)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if request.method != "GET":
            ref = request.headers.get("referer", "")
            base = get_settings().base_url
            nxt = ref[len(base):] if ref.startswith(base + "/") else "/"
        return RedirectResponse(f"/login?next={quote(nxt, safe='/')}", status_code=303)

    # Starlette's own errors too (an unknown address, the wrong method), which otherwise came back as raw JSON.
    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/") or request.headers.get("accept", "").startswith("application/json"):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        titles = {400: "Something's not right", 403: "Not allowed", 404: "Page not found",
                  405: "That doesn't open on its own", 413: "Too large", 429: "Slow down"}
        details = {"Not Found": "There's nothing at this address. The link may be incomplete, or the page has moved.",
                   "Method Not Allowed": "This address only works from a button or form on the site."}
        return render(request, "error.html", {"title": titles.get(exc.status_code, "Error"),
                                              "detail": details.get(exc.detail, exc.detail),
                                              "status": exc.status_code}, exc.status_code)

    max_body = (s.max_upload_mb * s.max_files_per_post + 10) * 1024 * 1024
    form_action = "'self'" + (f" {s.oidc_origin}" if s.oidc_origin else "")
    csp = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; object-src 'none'; "
           f"base-uri 'none'; frame-ancestors 'none'; form-action {form_action}")

    @app.middleware("http")
    async def _guards(request: Request, call_next):
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > max_body:
            return PlainTextResponse("Upload too large.", status_code=413)
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Content-Security-Policy", csp)
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.url.path.startswith(("/t/", "/tickets", "/desk", "/admin", "/my", "/projects", "/tasks")):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    return app


app = create_app()
