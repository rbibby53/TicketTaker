"""Knowledge base: public reading, agent editing."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import files, guard, kb, tickets
from ..auth import optional_user, require_agent, verify_csrf
from ..db import get_db
from ..models import KB_STATES, KB_VISIBILITY, KbArticle, Person, utcnow
from ..templating import flash, render
from .common import client_ip, read_form, text

router = APIRouter()


def _article(db: Session, number: str) -> KbArticle:
    a = db.scalar(select(KbArticle).where(KbArticle.number == number.upper()))
    if a is None:
        raise HTTPException(404, "Article not found.")
    return a


@router.get("/kb")
def kb_list(request: Request, q: str = "", cat: str = "", user: Person | None = Depends(optional_user),
            db: Session = Depends(get_db)):
    show_drafts = bool(user and user.is_agent)
    rows = kb.search(db, q, user, limit=100, published_only=not show_drafts)
    if cat:
        rows = [a for a in rows if a.category == cat]
    cats = db.execute(select(KbArticle.category, func.count()).where(KbArticle.state == "published",
                                                                     KbArticle.visibility.in_(kb.visible_levels(user)))
                      .group_by(KbArticle.category).order_by(KbArticle.category)).all()
    if not q:
        rows.sort(key=lambda a: (a.category, a.title.lower()))
    return render(request, "kb_list.html", {"rows": rows, "q": q, "cat": cat, "cats": cats})


@router.get("/kb/new")
def kb_new(request: Request, user: Person = Depends(require_agent)):
    return render(request, "kb_edit.html", {"a": None})


@router.post("/kb/new", dependencies=[Depends(verify_csrf)])
async def kb_create(request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    form = await read_form(request)
    a = KbArticle(number=tickets.next_number(db, "KB"), author_id=user.id)
    _apply(a, form)
    db.add(a)
    db.flush()
    await files.save_uploads(db, form.getlist("files"), uploader_id=user.id, article_id=a.id)
    db.commit()
    flash(request, f"{a.number} saved.")
    return RedirectResponse(f"/kb/{a.number}", status_code=303)


def _apply(a: KbArticle, form) -> None:
    a.title = text(form, "title", 200, True, "Title")
    a.summary = text(form, "summary", 400)
    a.body = text(form, "body", 200000)
    a.category = text(form, "category", 80) or "General"
    vis = form.get("visibility")
    a.visibility = vis if vis in KB_VISIBILITY else "public"
    st = form.get("state")
    st = st if st in KB_STATES else "draft"
    if st == "published" and a.state != "published":
        a.published_at = utcnow()
    a.state = st
    a.updated_at = utcnow()


@router.get("/kb/{number}")
def kb_view(number: str, request: Request, user: Person | None = Depends(optional_user),
            db: Session = Depends(get_db)):
    a = _article(db, number)
    if not kb.can_view(a, user):
        if user is None and a.state == "published" and a.visibility == "signed_in":
            return RedirectResponse(f"/login?next=/kb/{a.number}", status_code=303)
        raise HTTPException(404, "Article not found.")
    seen = request.session.get("kb_seen", [])
    if a.id not in seen:
        a.views += 1
        request.session["kb_seen"] = (seen + [a.id])[-50:]
        db.commit()
    related = [r for r in kb.search(db, a.title, user, limit=4) if r.id != a.id][:3]
    voted = a.id in request.session.get("kb_voted", [])
    return render(request, "kb_view.html", {"a": a, "related": related, "voted": voted})


@router.get("/kb/{number}/edit")
def kb_edit(number: str, request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    return render(request, "kb_edit.html", {"a": _article(db, number)})


@router.post("/kb/{number}/edit", dependencies=[Depends(verify_csrf)])
async def kb_save(number: str, request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    a = _article(db, number)
    form = await read_form(request)
    _apply(a, form)
    await files.save_uploads(db, form.getlist("files"), uploader_id=user.id, article_id=a.id)
    for aid in form.getlist("remove_file"):
        att = next((x for x in a.attachments if str(x.id) == str(aid)), None)
        if att is not None:
            att.article_id = None  # detach (file stays on disk for history; not reachable)
    db.commit()
    flash(request, f"{a.number} saved.")
    return RedirectResponse(f"/kb/{a.number}", status_code=303)


@router.post("/kb/{number}/helpful", dependencies=[Depends(verify_csrf)])
async def kb_helpful(number: str, request: Request, user: Person | None = Depends(optional_user),
                     db: Session = Depends(get_db)):
    a = _article(db, number)
    if not kb.can_view(a, user):
        raise HTTPException(404)
    form = await read_form(request)
    voted = request.session.get("kb_voted", [])
    if a.id not in voted and guard.hit("kb-vote", client_ip(request), [(30, 3600)]):
        if form.get("vote") == "yes":
            a.helpful_yes += 1
        else:
            a.helpful_no += 1
        request.session["kb_voted"] = (voted + [a.id])[-100:]
        db.commit()
    flash(request, "Thanks for the feedback.")
    return RedirectResponse(f"/kb/{a.number}", status_code=303)
