"""Agent workspace: dashboard, ticket lists, ticket form."""

from datetime import timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import files, kb, sla, tickets
from ..auth import require_agent, verify_csrf
from ..db import get_db
from ..models import (HOLD_REASONS, KINDS, OPEN_STATES, PROJECT_OPEN, RESOLUTION_CODES, STATES, TASK_OPEN,
                      Activity, Category, Group, Person, Project, Task, Ticket, TicketSla, TicketTriage, utcnow)
from ..templating import flash, render, today_local
from .common import clean_email, clean_watch_list, int_or_none, level, read_form, text

router = APIRouter()
PAGE = 50


def _ticket(db: Session, number: str) -> Ticket:
    t = db.scalar(select(Ticket).where(Ticket.number == number.upper()))
    if t is None:
        raise HTTPException(404, "Ticket not found.")
    return t


def _sla_flags(db: Session, ids: list[int]) -> dict[int, str]:
    """ticket id → worst running SLA status (breached / at_risk)."""
    if not ids:
        return {}
    now = utcnow()
    biz = sla.business_schedule(db)
    out: dict[int, str] = {}
    for s in db.scalars(select(TicketSla).where(TicketSla.ticket_id.in_(ids),
                                                TicketSla.stage.in_(("running", "paused")))).all():
        st = sla.view(s, now, biz)["status"]
        if st == "breached" or (st == "at_risk" and out.get(s.ticket_id) != "breached"):
            out[s.ticket_id] = st
    return out



def _ai_ready(db: Session, ids: list[int]) -> set[int]:
    """Tickets with an AI suggestion nobody has acted on yet."""
    if not ids:
        return set()
    return set(db.scalars(select(TicketTriage.ticket_id).where(TicketTriage.ticket_id.in_(ids),
                                                               TicketTriage.status == "done",
                                                               TicketTriage.decision == "")).all())


@router.get("/desk")
def dashboard(request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    my_groups = [g.id for g in user.groups]
    base = select(Ticket).options(selectinload(Ticket.requester), selectinload(Ticket.group)) \
        .where(Ticket.state.in_(OPEN_STATES))
    mine = db.scalars(base.where(Ticket.assignee_id == user.id)
                      .order_by(Ticket.priority, Ticket.updated_at.desc()).limit(25)).all()
    unassigned_q = base.where(Ticket.assignee_id.is_(None))
    if my_groups:
        unassigned_q = unassigned_q.where(or_(Ticket.group_id.in_(my_groups), Ticket.group_id.is_(None)))
    unassigned = db.scalars(unassigned_q.order_by(Ticket.priority, Ticket.created_at).limit(25)).all()
    breached_ids = db.scalars(select(TicketSla.ticket_id).join(Ticket)
                              .where(TicketSla.breached.is_(True), TicketSla.stage.in_(("running", "paused")),
                                     Ticket.state.in_(OPEN_STATES))).all()
    soon = utcnow() + timedelta(hours=8)
    risk_ids = db.scalars(select(TicketSla.ticket_id).join(Ticket)
                          .where(TicketSla.stage == "running", TicketSla.breached.is_(False),
                                 TicketSla.due_at <= soon, Ticket.state.in_(OPEN_STATES))).all()
    watch_ids = list(dict.fromkeys(list(breached_ids) + list(risk_ids)))[:25]
    watch = db.scalars(base.where(Ticket.id.in_(watch_ids)).order_by(Ticket.priority)).all() if watch_ids else []
    counts = dict(db.execute(select(Ticket.state, func.count()).where(Ticket.state.in_(OPEN_STATES))
                             .group_by(Ticket.state)).all())
    resolved_7 = db.scalar(select(func.count()).select_from(Ticket)
                           .where(Ticket.resolved_at >= utcnow() - timedelta(days=7))) or 0
    opened_7 = db.scalar(select(func.count()).select_from(Ticket)
                         .where(Ticket.created_at >= utcnow() - timedelta(days=7))) or 0
    tasks = db.scalars(select(Task).options(selectinload(Task.project))
                       .where(Task.assignee_id == user.id, Task.state.in_(TASK_OPEN))
                       .order_by(Task.due_date.is_(None), Task.due_date, Task.priority).limit(15)).all()
    projects = db.scalars(select(Project).options(selectinload(Project.tasks))
                          .where(Project.state.in_(PROJECT_OPEN))
                          .order_by(Project.due_date.is_(None), Project.due_date).limit(8)).all()
    flags = _sla_flags(db, [t.id for t in list(mine) + list(unassigned) + list(watch)])
    return render(request, "desk.html", {"mine": mine, "unassigned": unassigned, "watch": watch, "counts": counts,
                                         "resolved_7": resolved_7, "opened_7": opened_7, "tasks": tasks,
                                         "projects": projects, "flags": flags, "today": today_local(),
                                         "ai_ready": _ai_ready(db, [t.id for t in list(mine) + list(unassigned) + list(watch)]),
                                         "breached_n": len(set(breached_ids))})


@router.get("/tickets")
def ticket_list(request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db),
                q: str = "", state: str = "open", kind: str = "", who: str = "", group: str = "",
                priority: str = "", sla_f: str = "", page: int = 1):
    stmt = select(Ticket).options(selectinload(Ticket.requester), selectinload(Ticket.group),
                                  selectinload(Ticket.assignee))
    if state == "open":
        stmt = stmt.where(Ticket.state.in_(OPEN_STATES))
    elif state in STATES:
        stmt = stmt.where(Ticket.state == state)
    if kind in KINDS:
        stmt = stmt.where(Ticket.kind == kind)
    if who == "me":
        stmt = stmt.where(Ticket.assignee_id == user.id)
    elif who == "none":
        stmt = stmt.where(Ticket.assignee_id.is_(None))
    elif who.isdigit():
        stmt = stmt.where(Ticket.assignee_id == int(who))
    if group.isdigit():
        stmt = stmt.where(Ticket.group_id == int(group))
    elif group == "mine":
        stmt = stmt.where(Ticket.group_id.in_([g.id for g in user.groups] or [-1]))
    if priority.isdigit():
        stmt = stmt.where(Ticket.priority == int(priority))
    if sla_f == "breached":
        stmt = stmt.where(Ticket.id.in_(select(TicketSla.ticket_id).where(TicketSla.breached.is_(True))))
    q = q.strip()
    if q:
        like = f"%{q}%"
        stmt = stmt.outerjoin(Person, Ticket.requester_id == Person.id).where(or_(
            Ticket.number.ilike(like), Ticket.title.ilike(like), Ticket.description.ilike(like),
            Person.email.ilike(like), Person.name.ilike(like)))
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    page = max(1, page)
    rows = db.scalars(stmt.order_by(Ticket.priority, Ticket.updated_at.desc())
                      .offset((page - 1) * PAGE).limit(PAGE)).all()
    if q and len(rows) == 1 and rows[0].number.lower() == q.lower():
        return RedirectResponse(f"/tickets/{rows[0].number}", status_code=303)
    groups = db.scalars(select(Group).order_by(Group.name)).all()
    f = {"q": q, "state": state, "kind": kind, "who": who, "group": group, "priority": priority, "sla_f": sla_f}
    return render(request, "tickets.html", {
        "rows": rows, "total": total, "page": page, "pages": max(1, -(-total // PAGE)), "f": f,
        "qs": urlencode({k: v for k, v in f.items() if v}),
        "groups": groups, "agents": tickets.agents(db), "flags": _sla_flags(db, [t.id for t in rows]),
        "ai_ready": _ai_ready(db, [t.id for t in rows])})


@router.get("/tickets/new")
def ticket_new(request: Request, kind: str = "incident", user: Person = Depends(require_agent),
               db: Session = Depends(get_db)):
    return render(request, "ticket_new.html", {"kind": kind if kind in KINDS else "incident", **_form_lists(db),
                                               "values": {}, "errors": {}})


def _form_lists(db: Session) -> dict:
    return {"groups": db.scalars(select(Group).where(Group.active.is_(True)).order_by(Group.name)).all(),
            "categories": db.scalars(select(Category).where(Category.active.is_(True))
                                     .order_by(Category.sort, Category.name)).all(),
            "agents": tickets.agents(db),
            "projects": db.scalars(select(Project).where(Project.state.in_(PROJECT_OPEN)).order_by(Project.name)).all()}


@router.post("/tickets/new", dependencies=[Depends(verify_csrf)])
async def ticket_create(request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    form = await read_form(request)
    kind = form.get("kind") if form.get("kind") in KINDS else "incident"
    errors = {}
    title = text(form, "title", 200)
    if not title:
        errors["title"] = "Short description is required."
    email = clean_email(form.get("requester_email"))
    if form.get("requester_email") and not email:
        errors["requester_email"] = "Not a valid email address."
    if errors:
        return render(request, "ticket_new.html", {"kind": kind, **_form_lists(db), "values": dict(form),
                                                   "errors": errors}, 400)
    requester = tickets.person_for_email(db, email, text(form, "requester_name", 200)) if email else user
    gid, aid, cid = (int_or_none(form.get(k)) for k in ("group_id", "assignee_id", "category_id"))
    if "assignee_id" not in form:
        aid = user.id  # the form preselects the agent creating it
    t = tickets.create(db, kind=kind, title=title, description=text(form, "description", 50000),
                       requester=requester, opened_by=user, source="agent", impact=level(form.get("impact")),
                       urgency=level(form.get("urgency")), category=db.get(Category, cid) if cid else None,
                       group=db.get(Group, gid) if gid else None,
                       assignee=db.get(Person, aid) if aid else None,
                       notify=form.get("notify_requester") == "on" or requester.id == user.id)
    pid = int_or_none(form.get("project_id"))
    if pid and db.get(Project, pid):
        t.project_id = pid
    if t.assignee_id and t.state == "new":
        tickets.apply(db, t, user, {"state": "in_progress"})
    await files.save_uploads(db, form.getlist("files"), uploader_id=user.id, ticket_id=t.id)
    db.commit()
    flash(request, f"{t.number} created.")
    return RedirectResponse(f"/tickets/{t.number}", status_code=303)


@router.get("/tickets/{number}")
def ticket_view(number: str, request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    t = _ticket(db, number)
    now = utcnow()
    biz = sla.business_schedule(db)
    slas = [sla.view(s, now, biz) for s in t.slas]
    events = db.scalars(select(Activity).where(Activity.ticket_id == t.id).order_by(Activity.id)).all()
    timeline = sorted([("comment", c.created_at, c) for c in t.comments] +
                      [("event", e.created_at, e) for e in events], key=lambda x: (x[1], 0 if x[0] == "event" else 1))
    suggestions = kb.search(db, t.title, user, limit=3) if t.is_open else []
    others = db.scalars(select(Ticket).where(Ticket.requester_id == t.requester_id, Ticket.id != t.id)
                        .order_by(Ticket.created_at.desc()).limit(5)).all()
    from .. import triage

    ai = {"enabled": triage.enabled(db), "tri": t.triage,
          "preview": triage.preview(db, t, t.triage) if t.triage and t.triage.status == "done" else None}
    return render(request, "ticket.html", {"t": t, "slas": slas, "timeline": timeline, "suggestions": suggestions,
                                           "others": others, **_form_lists(db), "ai": ai,
                                           "requester_link": tickets.requester_link(t)})


@router.post("/tickets/{number}/update", dependencies=[Depends(verify_csrf)])
async def ticket_update(number: str, request: Request, user: Person = Depends(require_agent),
                        db: Session = Depends(get_db)):
    t = _ticket(db, number)
    form = await read_form(request)
    action = form.get("action") or "save"
    old_state = t.state
    # only fields present in the form change, so small quick-action forms can't clear anything
    changes: dict = {}
    if "title" in form:
        changes["title"] = text(form, "title", 200) or t.title
    if "impact" in form:
        changes["impact"] = level(form.get("impact"), t.impact)
    if "urgency" in form:
        changes["urgency"] = level(form.get("urgency"), t.urgency)
    for k, model in (("group_id", Group), ("assignee_id", Person), ("category_id", Category),
                     ("project_id", Project)):
        if k in form:
            v = int_or_none(form.get(k))
            changes[k] = v if v is None or db.get(model, v) is not None else getattr(t, k)
    if "watch_list" in form:
        changes["watch_list"] = clean_watch_list(str(form.get("watch_list") or ""))
    if form.get("kind") in KINDS:
        changes["kind"] = form.get("kind")
    st = form.get("state")
    if action == "assign_me":
        changes["assignee_id"] = user.id
    elif action == "resolve":
        st = "resolved"
    if st in STATES:
        changes["state"] = st
    if changes.get("state") == "on_hold":
        hr = form.get("hold_reason")
        changes["hold_reason"] = hr if hr in HOLD_REASONS else "awaiting_requester"
    if changes.get("state") == "resolved":
        rc = form.get("resolution_code")
        notes = text(form, "resolution_notes", 20000)
        if rc not in RESOLUTION_CODES or not notes:
            flash(request, "To resolve, pick a resolution code and write resolution notes (the requester sees them).",
                  "error")
            return RedirectResponse(f"/tickets/{t.number}#resolve", status_code=303)
        changes["resolution_code"], changes["resolution_notes"] = rc, notes
    tickets.apply(db, t, user, changes)

    if t.state != old_state:
        if t.state == "resolved":
            tickets.notify_public_update(db, t, user, None, f"{t.number} is resolved",
                                         [f"Resolution: {RESOLUTION_CODES.get(t.resolution_code, '')}",
                                          t.resolution_notes,
                                          "If it isn't fixed, open the ticket and choose Reopen. Otherwise it "
                                          "closes by itself in a few days."])
        elif t.state == "on_hold" and t.hold_reason == "awaiting_requester":
            tickets.notify_public_update(db, t, user, None, f"{t.number}: we need something from you",
                                         ["We've put this on hold until we hear back. Open the ticket to see the "
                                          "latest comment and reply."])
        elif t.state == "cancelled":
            tickets.notify_public_update(db, t, user, None, f"{t.number} was cancelled")
    db.commit()
    flash(request, "Saved.")
    return RedirectResponse(f"/tickets/{t.number}", status_code=303)


@router.post("/tickets/{number}/comment", dependencies=[Depends(verify_csrf)])
async def ticket_comment(number: str, request: Request, user: Person = Depends(require_agent),
                         db: Session = Depends(get_db)):
    t = _ticket(db, number)
    form = await read_form(request)
    internal = form.get("visibility") != "public"
    body = text(form, "body", 50000)
    uploads = [f for f in form.getlist("files") if getattr(f, "filename", "")]
    if not body and not uploads:
        flash(request, "Write something or attach a file.", "error")
        return RedirectResponse(f"/tickets/{t.number}#reply", status_code=303)
    c = tickets.add_comment(db, t, user, body or "(attached files)", internal=internal)
    await files.save_uploads(db, uploads, uploader_id=user.id, ticket_id=t.id, comment_id=c.id, internal=internal)
    then = form.get("then")
    if then == "hold" and t.is_open:
        tickets.apply(db, t, user, {"state": "on_hold", "hold_reason": "awaiting_requester"})
    elif t.state == "new" and not internal:
        tickets.apply(db, t, user, {"state": "in_progress"})
    if not internal:
        heading = (f"{t.number}: we need something from you" if then == "hold"
                   else f"New reply on {t.number}")
        tickets.notify_public_update(db, t, user, c, heading)
    else:
        if t.assignee_id and t.assignee_id != user.id and t.assignee and t.assignee.email and t.assignee.notify:
            from .. import mail
            mail.queue(db, t.assignee.email, f"[{t.number}] Work note from {user.label}",
                       heading=f"Work note on {t.number}", quote=c.body, quote_by=user.label,
                       button_url=tickets.agent_link(t), button_label="Open ticket", ticket_id=t.id)
    db.commit()
    flash(request, "Comment sent to the requester." if not internal else "Work note added.")
    return RedirectResponse(f"/tickets/{t.number}#c{c.id}", status_code=303)


@router.post("/tickets/{number}/triage", dependencies=[Depends(verify_csrf)])
async def ticket_triage(number: str, request: Request, user: Person = Depends(require_agent),
                        db: Session = Depends(get_db)):
    """Apply or dismiss the AI suggestion, or ask for a (new) one."""
    from .. import triage

    t = _ticket(db, number)
    form = await read_form(request)
    action = form.get("action")
    tri = t.triage
    if action == "run":
        if not triage.enabled(db):
            raise HTTPException(400, "AI triage is off.")
        if tri is None:
            triage.enqueue(db, t)
        else:
            tri.status, tri.attempts, tri.error, tri.waiting, tri.decision = "pending", 0, "", "", ""
            tri.orig_category_id, tri.orig_group_id = t.category_id, t.group_id
            tri.orig_impact, tri.orig_urgency, tri.created_at = t.impact, t.urgency, utcnow()
        db.commit()
        flash(request, "Asked the AI. The suggestion appears here in a few seconds.")
    elif tri is None or tri.status != "done":
        raise HTTPException(400, "There's no suggestion to act on.")
    elif action == "apply":
        triage.apply(db, t, tri, user)
        db.commit()
        flash(request, "Suggestion applied.")
    elif action == "dismiss":
        tri.decision, tri.decided_by_id, tri.decided_at = "dismissed", user.id, utcnow()
        db.commit()
        flash(request, "Suggestion dismissed.")
    return RedirectResponse(f"/tickets/{t.number}", status_code=303)


@router.post("/tickets/{number}/link", dependencies=[Depends(verify_csrf)])
async def ticket_new_link(number: str, request: Request, user: Person = Depends(require_agent),
                          db: Session = Depends(get_db)):
    """Invalidate the requester's old link and email a fresh one."""
    t = _ticket(db, number)
    tickets.rotate_link(t)
    tickets.log(db, user, "Requester link replaced (old links stop working)", ticket=t)
    if t.requester.email:
        from .. import mail
        mail.queue(db, t.requester.email, f"[{t.number}] New link to your ticket", heading="Your new ticket link",
                   lines=["The old link to this ticket no longer works. Use this one from now on."],
                   button_url=tickets.requester_link(t), button_label=f"View {t.number}", ticket_id=t.id)
    db.commit()
    flash(request, "New link emailed to the requester; old links no longer work.")
    return RedirectResponse(f"/tickets/{t.number}", status_code=303)
