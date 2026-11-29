"""The portal: everything a requester sees, with or without signing in."""

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import appsettings, files, guard, kb, mail, tickets
from ..auth import grant, granted, optional_user, verify_csrf
from ..catalog import collect
from ..config import get_settings
from ..db import get_db
from ..models import (OPEN_STATES, Attachment, CatalogItem, Category, KbArticle, Person, Ticket, utcnow)
from ..templating import flash, render
from .common import clean_email, client_ip, level, read_form, text

router = APIRouter()


def _public_ok(db: Session, user: Person | None) -> None:
    if user is None and not appsettings.get(db, "public_form"):
        raise HTTPException(403, "Please sign in to open a ticket.")


def _guard_ctx() -> dict:
    return {"ft": guard.form_token(), "challenge": guard.new_challenge()}


def _check_public(request: Request, form, db: Session, user: Person | None) -> str | None:
    """None = fine. 'bot' = silently drop. Anything else = message to show."""
    if user is not None:
        return None
    _public_ok(db, user)
    if form.get(guard.HONEYPOT):
        return "bot"
    if guard.check_form_token(form.get("ft")) or guard.check_pow(form.get("pow")):
        return "The spam check didn't finish. Wait a moment, then press Submit again."
    s = get_settings()
    if not guard.hit("submit-ip", client_ip(request), [(s.public_rate_per_hour, 3600), (s.public_rate_per_day, 86400)]):
        return "Too many requests from your network. Please try again later."
    return None


def _requester(db: Session, form, user: Person | None) -> tuple[Person | None, dict]:
    if user is not None:
        return user, {}
    errors = {}
    name = text(form, "name", 200)
    email = clean_email(form.get("email"))
    if not name:
        errors["name"] = "Tell us your name."
    if not email:
        errors["email"] = "We need a valid email address to send you updates."
    if errors:
        return None, errors
    if not guard.hit("submit-email", email, [(5, 3600), (15, 86400)]):
        errors["email"] = "Too many requests for this address. Please try again later."
        return None, errors
    return tickets.person_for_email(db, email, name), {}


def _fake_thanks(request: Request):
    return render(request, "thanks_bot.html", {})


# ------------------------------------------------------------------ home


@router.get("/healthz")
def healthz(db: Session = Depends(get_db)):
    db.execute(select(1))
    return {"ok": True}


@router.get("/")
def home(request: Request, user: Person | None = Depends(optional_user), db: Session = Depends(get_db)):
    items = db.scalars(select(CatalogItem).where(CatalogItem.active.is_(True))
                       .order_by(CatalogItem.sort, CatalogItem.name)).all()
    if user is None:
        items = [i for i in items if i.public]
    articles = kb.search(db, "", user, limit=6)
    mine = []
    if user is not None:
        mine = db.scalars(select(Ticket).where(or_(Ticket.requester_id == user.id, Ticket.opened_by_id == user.id),
                                               Ticket.state.in_(OPEN_STATES))
                          .order_by(Ticket.updated_at.desc()).limit(5)).all()
    return render(request, "home.html", {"items": items[:8], "articles": articles, "mine": mine})


# ------------------------------------------------------------------ report an issue


def _categories(db: Session):
    return db.scalars(select(Category).where(Category.active.is_(True)).order_by(Category.sort, Category.name)).all()


@router.get("/report")
def report_form(request: Request, user: Person | None = Depends(optional_user), db: Session = Depends(get_db)):
    _public_ok(db, user)
    return render(request, "report.html", {"categories": _categories(db), "values": {}, "errors": {},
                                           **_guard_ctx()})


@router.post("/report", dependencies=[Depends(verify_csrf)])
async def report_submit(request: Request, user: Person | None = Depends(optional_user),
                        db: Session = Depends(get_db)):
    form = await read_form(request)
    values = {k: form.get(k) for k in ("name", "email", "title", "description", "category_id", "impact", "urgency")}

    def again(errors: dict, msg: str | None = None, status: int = 400):
        if msg:
            errors["_form"] = msg
        return render(request, "report.html", {"categories": _categories(db), "values": values, "errors": errors,
                                               **_guard_ctx()}, status)

    verdict = _check_public(request, form, db, user)
    if verdict == "bot":
        return _fake_thanks(request)
    if verdict:
        return again({}, verdict, 429 if "Too many" in verdict else 400)
    errors: dict = {}
    title = text(form, "title", 200)
    description = text(form, "description", 20000)
    if not title:
        errors["title"] = "Give it a short summary."
    if not description:
        errors["description"] = "Tell us what's happening."
    if guard.looks_spammy(title, description) and user is None:
        errors["description"] = "Too many links. Remove some and try again."
    requester, rerr = _requester(db, form, user)
    errors.update(rerr)
    if errors:
        return again(errors)
    cat = db.get(Category, int(form.get("category_id"))) if str(form.get("category_id") or "").isdigit() else None
    t = tickets.create(db, kind="incident", title=title, description=description, requester=requester,
                       opened_by=user or requester, source="portal" if user else "public",
                       impact=level(form.get("impact")), urgency=level(form.get("urgency")),
                       category=cat if cat and cat.active else None)
    await files.save_uploads(db, form.getlist("files"), uploader_id=requester.id, ticket_id=t.id)
    db.commit()
    grant(request, t.id)
    return RedirectResponse(f"/t/{t.number}?new=1", status_code=303)


# ------------------------------------------------------------------ catalog


@router.get("/catalog")
def catalog(request: Request, user: Person | None = Depends(optional_user), db: Session = Depends(get_db)):
    items = db.scalars(select(CatalogItem).where(CatalogItem.active.is_(True))
                       .order_by(CatalogItem.section, CatalogItem.sort, CatalogItem.name)).all()
    sections: dict[str, list] = {}
    for i in items:
        sections.setdefault(i.section or "General", []).append(i)
    return render(request, "catalog.html", {"sections": sections})


def _item(db: Session, slug: str, user: Person | None) -> CatalogItem:
    item = db.scalar(select(CatalogItem).where(CatalogItem.slug == slug, CatalogItem.active.is_(True)))
    if item is None:
        raise HTTPException(404, "That catalog item doesn't exist (or was retired).")
    return item


@router.get("/catalog/{slug}")
def catalog_item(slug: str, request: Request, user: Person | None = Depends(optional_user),
                 db: Session = Depends(get_db)):
    item = _item(db, slug, user)
    if user is None and not item.public:
        return RedirectResponse(f"/login?next=/catalog/{slug}", status_code=303)
    _public_ok(db, user)
    return render(request, "catalog_item.html", {"item": item, "values": {}, "errors": {}, **_guard_ctx()})


@router.post("/catalog/{slug}", dependencies=[Depends(verify_csrf)])
async def catalog_submit(slug: str, request: Request, user: Person | None = Depends(optional_user),
                         db: Session = Depends(get_db)):
    item = _item(db, slug, user)
    if user is None and not item.public:
        raise HTTPException(403, "Sign in to request this.")
    form = await read_form(request)
    variables, errors, values = collect(item.fields, form)
    for k in ("name", "email", "title", "details", "urgency"):
        values[f"_{k}"] = form.get(k)

    def again(errs: dict, msg: str | None = None, status: int = 400):
        if msg:
            errs["_form"] = msg
        return render(request, "catalog_item.html", {"item": item, "values": values, "errors": errs,
                                                     **_guard_ctx()}, status)

    verdict = _check_public(request, form, db, user)
    if verdict == "bot":
        return _fake_thanks(request)
    if verdict:
        return again({}, verdict, 429 if "Too many" in verdict else 400)
    details = text(form, "details", 20000)
    title = text(form, "title", 200) or item.name
    if user is None and guard.looks_spammy(details, *[str(v["value"]) for v in variables]):
        errors["details"] = "Too many links. Remove some and try again."
    requester, rerr = _requester(db, form, user)
    errors.update({("_" + k): v for k, v in rerr.items()})
    if errors:
        return again(errors)
    t = tickets.create(db, kind="request", title=title, description=details, requester=requester, opened_by=user or requester,
                       source="portal" if user else "public", impact=3,
                       urgency=level(form.get("urgency"), item.default_urgency), catalog_item=item,
                       variables=variables)
    await files.save_uploads(db, form.getlist("files"), uploader_id=requester.id, ticket_id=t.id)
    db.commit()
    grant(request, t.id)
    return RedirectResponse(f"/t/{t.number}?new=1", status_code=303)


# ------------------------------------------------------------------ requester ticket view


def _ticket(db: Session, number: str) -> Ticket | None:
    return db.scalar(select(Ticket).where(Ticket.number == number.upper()))


def _viewer(request: Request, db: Session, t: Ticket, user: Person | None) -> Person:
    """Who is acting on the requester page (the signed-in person, else the requester the link belongs to)."""
    if user is not None and tickets.visible_to(t, user, set()):
        return user
    if t.id in granted(request):
        return t.requester
    raise HTTPException(404, "Ticket not found, or your link has expired.")


@router.get("/t/{number}")
def requester_ticket(number: str, request: Request, k: str | None = None, new: int = 0,
                     user: Person | None = Depends(optional_user), db: Session = Depends(get_db)):
    t = _ticket(db, number)
    if t is None:
        return render(request, "link_invalid.html", {}, 404)
    if k is not None:
        if tickets.check_token(t, k):
            grant(request, t.id)
            return RedirectResponse(f"/t/{t.number}", status_code=303)
        return render(request, "link_invalid.html", {}, 404)
    if user is not None and user.is_agent and not new:
        return RedirectResponse(f"/tickets/{t.number}", status_code=303)
    if not tickets.visible_to(t, user, granted(request)):
        return render(request, "link_invalid.html", {}, 404)
    timeline = [c for c in t.comments if not c.internal]
    att = [a for a in t.attachments if not a.internal]
    from .. import assistant

    return render(request, "ticket_public.html", {"t": t, "timeline": timeline, "attachments": att, "new": new,
                                                  "link": tickets.requester_link(t) if new else None,
                                                  "auto_answer": t.is_open and assistant.answer_of(db, t.id) is not None})


@router.post("/t/{number}/comment", dependencies=[Depends(verify_csrf)])
async def requester_comment(number: str, request: Request, user: Person | None = Depends(optional_user),
                            db: Session = Depends(get_db)):
    t = _ticket(db, number)
    if t is None:
        raise HTTPException(404)
    actor = _viewer(request, db, t, user)
    form = await read_form(request)
    action = form.get("action") or "comment"
    body = text(form, "body", 20000)
    uploads = [f for f in form.getlist("files") if getattr(f, "filename", "")]
    if not guard.hit("req-comment", f"{client_ip(request)}:{t.id}", [(30, 3600)]):
        raise HTTPException(429, "That's a lot of updates. Please wait a bit.")

    if action == "close":
        if t.state != "resolved":
            raise HTTPException(400, "Only resolved tickets can be closed.")
        c = tickets.add_comment(db, t, actor, body, internal=False) if body else None
        tickets.apply(db, t, actor, {"state": "closed"})
        tickets.log(db, actor, "Requester confirmed it's fixed", ticket=t)
        flash(request, "Thanks for confirming. The ticket is closed.")
    elif action == "reopen":
        if t.state != "resolved":
            raise HTTPException(400, "Only resolved tickets can be reopened.")
        if not body:
            flash(request, "Tell us what's still wrong so we can reopen it.", "error")
            return RedirectResponse(f"/t/{t.number}#reply", status_code=303)
        c = tickets.add_comment(db, t, actor, body, internal=False)
        tickets.apply(db, t, actor, {"state": "in_progress", "resolution_code": "", "resolution_notes": ""})
        tickets.log(db, actor, "Reopened by the requester", ticket=t)
        tickets.notify_requester_update(db, t, actor, c, f"{t.number} was reopened by {actor.label}")
        flash(request, "Reopened. We'll take another look.")
    elif action == "solved":
        from .. import assistant

        if not t.is_open or assistant.answer_of(db, t.id) is None:
            raise HTTPException(400, "There's no automatic answer to confirm.")
        if body:
            tickets.add_comment(db, t, actor, body, internal=False)
        assistant.solved_by_answer(db, t, actor)
        tickets.notify_requester_update(db, t, actor, None, f"{t.number} was solved by the automatic answer")
        flash(request, "Great, glad that fixed it. The ticket is resolved; reopen it from here if the problem returns.")
    elif action == "cancel":
        if not t.is_open:
            raise HTTPException(400, "This ticket is already finished.")
        c = tickets.add_comment(db, t, actor, body or "Cancelled by the requester.", internal=False)
        tickets.apply(db, t, actor, {"state": "cancelled"})
        tickets.notify_requester_update(db, t, actor, c, f"{t.number} was cancelled by {actor.label}")
        flash(request, "Cancelled. Thanks for letting us know.")
    else:
        if t.state in ("closed", "cancelled"):
            raise HTTPException(400, "This ticket is closed. Open a new one if you still need help.")
        if not body and not uploads:
            flash(request, "Write a comment or attach a file.", "error")
            return RedirectResponse(f"/t/{t.number}#reply", status_code=303)
        c = tickets.add_comment(db, t, actor, body or "(attached files)", internal=False)
        if t.state == "on_hold" and t.hold_reason == "awaiting_requester":
            tickets.apply(db, t, actor, {"state": "in_progress"})
        tickets.log(db, actor, "Requester added a comment", ticket=t)
        tickets.notify_requester_update(db, t, actor, c, f"New comment on {t.number} from {actor.label}")
        await files.save_uploads(db, uploads, uploader_id=actor.id, ticket_id=t.id, comment_id=c.id)
        flash(request, "Added. We've let the team know.")
    db.commit()
    return RedirectResponse(f"/t/{t.number}", status_code=303)


# ------------------------------------------------------------------ my tickets / find


@router.get("/my")
def my_tickets(request: Request, user: Person | None = Depends(optional_user), db: Session = Depends(get_db),
               show: str = "open"):
    if user is None:
        return RedirectResponse("/find", status_code=303)
    stmt = select(Ticket).where(or_(Ticket.requester_id == user.id, Ticket.opened_by_id == user.id))
    if show != "all":
        stmt = stmt.where(Ticket.state.in_(OPEN_STATES + ("resolved",)))
    rows = db.scalars(stmt.order_by(Ticket.updated_at.desc()).limit(200)).all()
    return render(request, "my.html", {"rows": rows, "show": show})


@router.get("/find")
def find_form(request: Request, user: Person | None = Depends(optional_user)):
    return render(request, "find.html", {"sent": False, **_guard_ctx()})


@router.post("/find", dependencies=[Depends(verify_csrf)])
async def find_submit(request: Request, user: Person | None = Depends(optional_user), db: Session = Depends(get_db)):
    form = await read_form(request)
    email = clean_email(form.get("email"))
    if form.get(guard.HONEYPOT):
        return render(request, "find.html", {"sent": True})
    if not email:
        return render(request, "find.html", {"sent": False, "error": "Enter the email address you used.",
                                             **_guard_ctx()}, 400)
    if guard.check_form_token(form.get("ft")) or guard.check_pow(form.get("pow")):
        return render(request, "find.html", {"sent": False, **_guard_ctx(),
                                             "error": "The spam check didn't finish. Wait a moment and try again."},
                      400)
    ok_ip = guard.hit("find-ip", client_ip(request), [(5, 3600), (20, 86400)])
    ok_mail = guard.hit("find-email", email, [(2, 3600), (5, 86400)])
    if ok_ip and ok_mail:
        p = db.scalar(select(Person).where(func.lower(Person.email) == email))
        if p is not None:
            since = utcnow() - timedelta(days=60)
            rows = db.scalars(select(Ticket).where(Ticket.requester_id == p.id,
                                                   or_(Ticket.state.in_(OPEN_STATES), Ticket.updated_at >= since))
                              .order_by(Ticket.updated_at.desc()).limit(30)).all()
            if rows:
                lines = [f"{t.number}: {t.title} ({t.state.replace('_', ' ')})\n{tickets.requester_link(t)}"
                         for t in rows]
                mail.queue(db, email, f"Your {get_settings().app_name} tickets",
                           heading="Links to your tickets",
                           lines=["Someone (hopefully you) asked for links to the tickets opened with this "
                                  "address. Each link opens that ticket without signing in:"] + lines,
                           footer="If you didn't ask for this, you can ignore it. The links only work for these "
                                  "tickets.")
                db.commit()
    return render(request, "find.html", {"sent": True})


# ------------------------------------------------------------------ files + suggestions


@router.get("/files/{att_id}/{name}")
def get_file(att_id: int, name: str, request: Request, dl: int = 0, user: Person | None = Depends(optional_user),
             db: Session = Depends(get_db)):
    a = db.get(Attachment, att_id)
    if a is None:
        raise HTTPException(404)
    is_agent = bool(user and user.is_agent)
    if a.ticket_id:
        t = db.get(Ticket, a.ticket_id)
        if t is None or not tickets.visible_to(t, user, granted(request)) or (a.internal and not is_agent):
            raise HTTPException(404)
    elif a.article_id:
        art = db.get(KbArticle, a.article_id)
        if art is None or not kb.can_view(art, user):
            raise HTTPException(404)
    elif not is_agent:  # task attachments: team only
        raise HTTPException(404)
    return files.serve(a, download=bool(dl))


@router.get("/api/kb/suggest")
def kb_suggest(q: str = "", user: Person | None = Depends(optional_user), db: Session = Depends(get_db)):
    if len(kb.words(q)) == 0:
        return JSONResponse({"results": []})
    rows = kb.search(db, q, user, limit=5)
    return JSONResponse({"results": [{"number": a.number, "title": a.title, "summary": a.summary,
                                      "url": f"/kb/{a.number}"} for a in rows]},
                        headers={"Cache-Control": "no-store"})
