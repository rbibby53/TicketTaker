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
            Person.matches(q)))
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

    from .. import assistant

    rocky = None
    # Tickets the server checks opened: Rocky is the requester and the rules already set category and priority, so no
    # reply drafts, no triage panel, no requester link, and notes default to internal.
    automated = t.source == "monitor"
    check = None
    if automated:
        from ..models import MonitorIssue

        mi = db.scalar(select(MonitorIssue).where(MonitorIssue.ticket_id == t.id))
        check = {"scope": mi.scope if mi else None, "present": bool(mi and mi.cleared_at is None),
                 "last_seen": mi.last_seen if mi else None}
    if not automated and (triage.enabled(db) or assistant.latest(db, t.id)):
        r = assistant.latest(db, t.id)
        use = int_or_none(request.query_params.get("use_draft"))
        if r is not None and use == r.id and r.status == "done" and r.decision == "":
            r.decision = "used"
            db.commit()
        rocky = {"name": assistant.name(db), "r": r, "answer": assistant.answer_of(db, t.id),
                 "prefill": r.body if (r is not None and use == r.id) else "",
                 "cited": [e for e in (r.evidence if r else []) if e["id"] in (r.cited if r else [])],
                 "other": [e for e in (r.evidence if r else []) if e["id"] not in (r.cited if r else [])]}
    ai = {"enabled": triage.enabled(db) and not automated, "tri": None if automated else t.triage,
          "preview": triage.preview(db, t, t.triage) if t.triage and t.triage.status == "done" else None}
    from .. import ops

    opsx = None
    if ops.enabled():
        import json

        runs = ops.latest(db, t.id)
        health = {}
        for r in runs:  # newest first: the latest finished Plex check per server
            if r.action == "plex-health" and r.status == "ok" and r.target not in health:
                health[r.target] = r
        last_draft = next((r for r in runs if r.action == "site-draft"), None)
        draft = last_draft.payload if last_draft and not last_draft.payload.get("done") else None
        opsx = {"targets": list(ops.targets()), "runs": runs, "health": health,
                "running": any(r.status == "running" for r in runs),
                "sites": sorted(ops.sites()), "service": t.triage.service if t.triage else "",
                "site": t.triage.site if t.triage else "",
                "draft": draft,
                "applied": [r for r in runs if r.action == "site-apply" and r.status == "ok"
                            and not any(x.action == "site-revert" and x.status == "ok"
                                        and x.payload.get("journal") == r.result.get("journal") for x in runs)]}
    return render(request, "ticket.html", {"t": t, "slas": slas, "timeline": timeline, "suggestions": suggestions,
                                           "others": others, **_form_lists(db), "ai": ai, "ops": opsx, "rocky": rocky,
                                           "requester_link": tickets.requester_link(t), "automated": automated,
                                           "check": check})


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


# ------------------------------------------------------------------ assistant


@router.post("/tickets/{number}/assistant", dependencies=[Depends(verify_csrf)])
async def ticket_assistant(number: str, request: Request, user: Person = Depends(require_agent),
                           db: Session = Depends(get_db)):
    from .. import assistant
    from ..models import AssistantReply

    t = _ticket(db, number)
    form = await read_form(request)
    action = form.get("action")
    if action == "ask":
        if not triage_enabled(db):
            raise HTTPException(400, "The AI is off.")
        assistant.enqueue(db, t, kind="draft", by=user)
        db.commit()
        flash(request, f"Asked {assistant.name(db)}. The suggestion appears here in a few seconds.")
    elif action == "dismiss":
        r = db.get(AssistantReply, int_or_none(form.get("id")) or 0)
        if r is None or r.ticket_id != t.id:
            raise HTTPException(400, "Nothing to dismiss.")
        r.decision = "dismissed"
        db.commit()
    return RedirectResponse(f"/tickets/{t.number}", status_code=303)


@router.post("/tickets/{number}/kb-draft", dependencies=[Depends(verify_csrf)])
async def ticket_kb_draft(number: str, request: Request, user: Person = Depends(require_agent),
                          db: Session = Depends(get_db)):
    """Write a knowledge-base draft from a resolved ticket (agents only, never published by itself)."""
    from .. import kbdraft, triage

    t = _ticket(db, number)
    if not triage_enabled(db):
        raise HTTPException(400, "The AI is off.")
    if not kbdraft.can_draft(t):
        raise HTTPException(400, "Only a resolved ticket with resolution notes can become an article.")
    try:
        a = kbdraft.from_ticket(db, t, user)
    except kbdraft.NothingToWrite as e:
        db.rollback()
        flash(request, f"No article drafted: {e}", "error")
        return RedirectResponse(f"/tickets/{t.number}", status_code=303)
    except triage.Busy as e:
        db.rollback()
        flash(request, f"{e} Try again in a while.", "error")
        return RedirectResponse(f"/tickets/{t.number}", status_code=303)
    except triage.TriageError as e:
        db.rollback()
        flash(request, f"The AI couldn't write a draft: {e}", "error")
        return RedirectResponse(f"/tickets/{t.number}", status_code=303)
    db.commit()
    flash(request, f"{a.number} is an AI draft from {t.number}, visible to agents only. Check every step before you publish it.")
    return RedirectResponse(f"/kb/{a.number}/edit", status_code=303)


def triage_enabled(db: Session) -> bool:
    from .. import triage

    return triage.enabled(db)


# ------------------------------------------------------------------ troubleshooting (ops helper)


@router.post("/tickets/{number}/ops", dependencies=[Depends(verify_csrf)])
async def ticket_ops(number: str, request: Request, user: Person = Depends(require_agent),
                     db: Session = Depends(get_db)):
    """Plex check / restart / update on one server. Changing actions are confirmed in the browser first."""
    from .. import ops

    t = _ticket(db, number)
    form = await read_form(request)
    action, target = form.get("action"), form.get("target")
    if action not in ("plex-health", "plex-restart", "plex-update") or target not in ops.targets():
        raise HTTPException(400, "Unknown action or server.")
    ops.start(db, t, target, action, user)
    flash(request, f"{ops.ACTIONS[action][0]} on {target} started. The result appears here and as a work note.")
    return RedirectResponse(f"/tickets/{t.number}#ops", status_code=303)


def _site_or_400(label: str) -> dict:
    from .. import ops

    s = ops.sites().get(label)
    if s is None:
        raise HTTPException(400, "Unknown site.")
    return s


@router.post("/tickets/{number}/site", dependencies=[Depends(verify_csrf)])
async def ticket_site(number: str, request: Request, user: Person = Depends(require_agent),
                      db: Session = Depends(get_db)):
    """Site edit steps: draft (model) → find → preview → apply → undo."""
    import json

    from .. import ops, triage
    from ..models import OpsRun

    t = _ticket(db, number)
    form = await read_form(request)
    step = form.get("step")
    label = str(form.get("site") or "")
    draft = {"all": form.get("all") == "on", "site": label, "file": text(form, "file", 400),
             "find": str(form.get("find") or "")[:2000],
             "replace": str(form.get("replace") or "")[:4000]}

    if step == "undo":
        run = db.get(OpsRun, int_or_none(form.get("run")) or 0)
        if run is None or run.ticket_id != t.id or run.action != "site-apply" or run.status != "ok":
            raise HTTPException(400, "Nothing to undo.")
        ops.start(db, t, run.target, "site-revert", user, {"journal": run.result.get("journal"),
                                                            "label": run.payload.get("label")})
        flash(request, "Undo started.")
        return RedirectResponse(f"/tickets/{t.number}#ops", status_code=303)

    s = _site_or_400(label)
    if step == "draft":
        try:
            d = ops.draft_site_edit(db, t, label)
        except triage.TriageError as e:
            flash(request, f"The model couldn't draft it: {e}", "error")
            return RedirectResponse(f"/tickets/{t.number}#ops", status_code=303)
        draft.update(find=d["find"], replace=d["replace"], note=d["note"], file="")
        if not d["find"]:
            flash(request, "The model didn't find a concrete text change in this ticket. Fill in the fields yourself.",
                  "error")
    if step in ("draft", "find") and draft["find"] and not draft["file"]:
        res = ops.call(s["target"], "site-find", s["name"], ops.b64({"text": draft["find"]}))
        matches = res.get("matches", []) if res.get("ok") else []
        draft["matches"] = matches
        if not res.get("ok"):
            flash(request, res.get("error", "Search failed."), "error")
        elif len(matches) == 1:  # one file: use it; several places in it → "every place in this file"
            draft["file"] = matches[0]["file"]
            draft["all"] = draft["all"] or matches[0]["count"] > 1
        elif not matches:
            flash(request, f"“{draft['find']}” wasn't found on {label}. Adjust the text to find.", "error")
    if draft["file"] and draft["find"] and step in ("draft", "find", "preview"):
        res = ops.call(s["target"], "site-preview", s["name"],
                       ops.b64({k: draft[k] for k in ("file", "find", "replace", "all")}))
        if res.get("ok"):
            draft.update(diff=res["diff"], sha=res["sha"], count=res.get("count", 1))
        else:
            flash(request, res.get("error", "Preview failed."), "error")
    if step == "apply":
        sha = str(form.get("sha") or "")
        if not (draft["file"] and draft["find"] and sha):
            raise HTTPException(400, "Preview the change first.")
        ops.start(db, t, s["target"], "site-apply", user,
                  {"site": s["name"], "label": label, "file": draft["file"], "find": draft["find"],
                   "replace": draft["replace"], "sha": sha, "all": draft["all"]})
        _save_draft(db, t, s["target"], user, {**draft, "done": True})
        flash(request, "Applying the change. The result and an Undo button appear below.")
        return RedirectResponse(f"/tickets/{t.number}#ops", status_code=303)
    if step == "discard":
        draft["done"] = True
    _save_draft(db, t, s["target"], user, draft)
    return RedirectResponse(f"/tickets/{t.number}#ops", status_code=303)


def _save_draft(db: Session, t: Ticket, target: str, user: Person, draft: dict) -> None:
    """Site-edit drafts live in the database (a diff is far too big for the session cookie)."""
    import json

    from ..models import OpsRun

    db.add(OpsRun(ticket_id=t.id, target=target, action="site-draft", status="ok", started_by_id=user.id,
                  payload_json=json.dumps(draft)[:200000], finished_at=utcnow()))
    db.commit()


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
