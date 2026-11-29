import hashlib
import secrets
from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from . import md
from .config import get_settings
from .files import human_size
from .models import (FIELD_TYPES, HOLD_REASONS, IMPACT_HELP, KB_STATES, KB_VISIBILITY, KINDS, LEVELS,
                     PRIORITIES, PROJECT_STATES, RESOLUTION_CODES, STATES, TASK_STATES, URGENCY_HELP)
from .sla import fmt_duration

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
STATIC_DIR = Path(__file__).parent / "static"


def _asset_version() -> str:
    h = hashlib.sha256()
    for f in sorted(STATIC_DIR.rglob("*")):
        if f.is_file():
            h.update(f.relative_to(STATIC_DIR).as_posix().encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:10]


ASSET_VERSION = _asset_version()


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        request.session["csrf"] = tok
    return tok


def local(dt: datetime | None, fmt: str = "%b %-d, %Y %-I:%M %p") -> str:
    if dt is None:
        return ""
    return dt.replace(tzinfo=timezone.utc).astimezone(get_settings().tz).strftime(fmt)


def ago(dt: datetime | None) -> str:
    if dt is None:
        return ""
    secs = int((datetime.now(timezone.utc).replace(tzinfo=None) - dt).total_seconds())
    if secs < 0:
        return "just now"
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60} min ago"
    if secs < 86400:
        h = secs // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = secs // 86400
    if d < 30:
        return f"{d} day{'s' if d != 1 else ''} ago"
    return local(dt, "%b %-d, %Y")


def day(d: date | None) -> str:
    return d.strftime("%b %-d, %Y") if d else ""


def today_local() -> date:
    return datetime.now(get_settings().tz).date()


templates.env.globals.update(
    V=ASSET_VERSION, STATES=STATES, KINDS=KINDS, LEVELS=LEVELS, PRIORITIES=PRIORITIES, HOLD_REASONS=HOLD_REASONS,
    RESOLUTION_CODES=RESOLUTION_CODES, IMPACT_HELP=IMPACT_HELP, URGENCY_HELP=URGENCY_HELP,
    PROJECT_STATES=PROJECT_STATES, TASK_STATES=TASK_STATES, KB_VISIBILITY=KB_VISIBILITY, KB_STATES=KB_STATES,
    FIELD_TYPES=FIELD_TYPES, today=today_local,
)
templates.env.filters.update(md=md.render, plain=md.plain, local=local, ago=ago, day=day, size=human_size,
                             dur=fmt_duration)


def render(request: Request, name: str, ctx: dict | None = None, status_code: int = 200):
    from . import appsettings
    from .db import SessionLocal

    s = get_settings()
    with SessionLocal() as db:
        portal = {k: appsettings.get(db, k) for k in ("support_name", "public_form", "portal_title",
                                                       "portal_intro", "assistant_name")}
    base = {
        "user": getattr(request.state, "user", None),
        "csrf": csrf_token(request),
        "settings": s,
        "portal": portal,
        "flash": request.session.pop("flash", None),
        "path": request.url.path,
    }
    base.update(ctx or {})
    return templates.TemplateResponse(request, name, base, status_code=status_code)


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"message": message, "kind": kind}
