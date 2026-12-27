import json
import logging
import secrets
from urllib.parse import quote, urlencode

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db
from .models import Person, Ticket, utcnow
from .templating import render
from .tickets import grant_key

log = logging.getLogger(__name__)
router = APIRouter()
oauth = OAuth()
_registered = False


class LoginRequired(Exception):
    pass


def _client():
    global _registered
    s = get_settings()
    if not _registered:
        oauth.register(
            name="sso",
            client_id=s.oidc_client_id,
            client_secret=s.oidc_client_secret,
            server_metadata_url=s.oidc_metadata_url,
            client_kwargs={"scope": s.oidc_scopes, "code_challenge_method": "S256"},
        )
        _registered = True
    return oauth.sso


# ------------------------------------------------------------------ dependencies


def optional_user(request: Request, db: Session = Depends(get_db)) -> Person | None:
    pid = request.session.get("pid")
    p = db.get(Person, pid) if pid else None
    if p is not None and (not p.is_active or not p.sub):
        request.session.pop("pid", None)
        p = None
    request.state.user = p
    return p


def current_user(request: Request, user: Person | None = Depends(optional_user)) -> Person:
    if user is None:
        raise LoginRequired()
    return user


def require_agent(request: Request, user: Person = Depends(current_user)) -> Person:
    if not user.is_agent:
        raise HTTPException(403, "This part is for the support team.")
    return user


def require_admin(request: Request, user: Person = Depends(current_user)) -> Person:
    if not user.is_admin:
        raise HTTPException(403, "Only admins can change settings.")
    return user


async def verify_csrf(request: Request) -> None:
    expected = request.session.get("csrf")
    sent = request.headers.get("x-csrf-token")
    if sent is None:
        form = await request.form()
        sent = form.get("csrf")
    if not expected or not sent or not secrets.compare_digest(str(sent), str(expected)):
        raise HTTPException(400, "This form expired. Go back, refresh the page, and try again.")


def granted(request: Request, t: Ticket) -> set[int]:
    """{t.id} if this browser opened ticket t with its requester link, and the link hasn't been replaced since."""
    want = f"{t.id}:{grant_key(t)}"
    return {t.id} if any(secrets.compare_digest(str(x), want) for x in request.session.get("grants", [])) else set()


def grant(request: Request, t: Ticket) -> None:
    g = [x for x in request.session.get("grants", []) if isinstance(x, str) and not x.startswith(f"{t.id}:")]
    g.append(f"{t.id}:{grant_key(t)}")
    request.session["grants"] = g[-100:]


# ------------------------------------------------------------------ linking


def display_name(claims: dict) -> str:
    """What to call the person: their preferred name when the sign-in provider sends one (the OIDC
    `nickname` claim), else their full name. Some providers put the username in `nickname` (Authentik's
    default profile scope does), and without `preferred_username` this app takes the username from it;
    either way that is not a preferred name, so it is ignored."""
    nick = " ".join(str(claims.get("nickname") or "").split())[:40]
    username = str(claims.get("preferred_username") or "").strip()
    if nick and username and nick.lower() != username.lower():
        return nick
    return (claims.get("name") or "").strip()


def upsert_from_claims(db: Session, claims: dict) -> Person:
    s = get_settings()
    sub = claims.get("sub")
    if not sub:
        raise HTTPException(400, "The sign-in provider didn't return a subject (sub).")
    username = claims.get("preferred_username") or claims.get("nickname")
    email = (claims.get("email") or "").strip().lower() or None

    p = db.scalar(select(Person).where(Person.sub == sub))
    if p is None and email:
        # someone who used the public form before signing in: same person, keep their tickets
        p = db.scalar(select(Person).where(func.lower(Person.email) == email, Person.sub.is_(None)))
    if p is None:
        p = Person()
        db.add(p)
    if email and p.email != email:
        clash = db.scalar(select(Person).where(func.lower(Person.email) == email, Person.id != (p.id or 0)))
        if clash is None:
            p.email = email
    p.sub = sub
    p.username = username or p.username
    p.name = display_name(claims) or p.name or username or email or "User"
    p.is_active = True
    p.last_login = utcnow()
    groups = claims.get("groups")
    if isinstance(groups, list):
        gs = sorted({str(g) for g in groups})
        p.groups_json = json.dumps(gs)
        p.is_admin = bool(s.oidc_admin_group) and s.oidc_admin_group in gs
        p.is_agent = p.is_admin or (bool(s.oidc_agent_group) and s.oidc_agent_group in gs)
    db.commit()
    return p


def _safe_next(nxt: str | None) -> str:
    if nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
        return nxt
    return "/"


@router.get("/login")
async def login(request: Request, next: str | None = None, canon: int = 0, db: Session = Depends(get_db)):
    s = get_settings()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if not s.dev_mode and not canon and host and host.lower() != s.base_host:
        return RedirectResponse(f"{s.base_url}/login?canon=1&next={quote(_safe_next(next))}", status_code=307)
    request.session["next"] = _safe_next(next)
    if s.dev_mode:
        people = db.scalars(select(Person).where(Person.sub.is_not(None)).order_by(Person.name)).all()
        return render(request, "dev_login.html", {"people": people})
    try:
        return await _client().authorize_redirect(request, s.base_url + "/auth/callback")
    except Exception as e:
        log.exception("OIDC discovery failed")
        return render(request, "error.html", {"title": "Can't reach sign-in", "detail": str(e)}, 502)


@router.get("/auth/callback")
async def callback(request: Request, db: Session = Depends(get_db)):
    s = get_settings()
    client = _client()
    try:
        token = await client.authorize_access_token(request)
    except OAuthError as e:
        return render(request, "error.html", {"title": "Sign-in failed", "detail": e.description or e.error}, 400)
    claims = dict(token.get("userinfo") or {})
    try:
        claims.update({k: v for k, v in (await client.userinfo(token=token)).items() if v is not None})
    except Exception:
        log.debug("userinfo call failed; using id_token claims", exc_info=True)
    if s.oidc_allowed_group and s.oidc_allowed_group not in (claims.get("groups") or []):
        return render(request, "error.html", {"title": "Not allowed",
                                              "detail": "Your account can't use this site."}, 403)
    p = upsert_from_claims(db, claims)
    nxt = request.session.pop("next", "/")
    grants = request.session.get("grants", [])
    request.session.clear()
    request.session["pid"] = p.id
    request.session["grants"] = grants
    return RedirectResponse(_safe_next(nxt) if nxt != "/" else ("/desk" if p.is_agent else "/my"),
                            status_code=303)


@router.post("/dev-login")
async def dev_login(request: Request, person_id: int | None = Form(None), new_name: str | None = Form(None),
                    role: str = Form("admin"), db: Session = Depends(get_db)):
    if not get_settings().dev_mode:
        raise HTTPException(404)
    if new_name and new_name.strip():
        nm = new_name.strip()[:150]
        p = Person(name=nm, sub=f"dev-{secrets.token_hex(4)}",
                   email=f"{nm.lower().replace(' ', '.')}@example.test",
                   is_admin=role == "admin", is_agent=role in ("admin", "agent"))
        db.add(p)
        db.commit()
    else:
        p = db.get(Person, person_id) if person_id else None
        if p is None:
            raise HTTPException(400, "Pick someone")
    nxt = request.session.pop("next", "/")
    request.session.clear()
    request.session["pid"] = p.id
    return RedirectResponse(_safe_next(nxt), status_code=303)


@router.post("/logout", dependencies=[Depends(verify_csrf)])
async def logout(request: Request):
    request.session.clear()
    s = get_settings()
    if s.dev_mode:
        return RedirectResponse("/", status_code=303)
    try:
        meta = await _client().load_server_metadata()
        end = meta.get("end_session_endpoint")
    except Exception:
        end = None
    if end:
        return RedirectResponse(end + "?" + urlencode({"client_id": s.oidc_client_id,
                                                       "post_logout_redirect_uri": s.base_url + "/"}),
                                status_code=303)
    return RedirectResponse("/", status_code=303)
