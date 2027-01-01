"""Admin: groups, categories, catalog, SLAs, portal settings, people, outbox, backups."""

import json
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import appsettings, backup, claude, mail, weekly
from ..auth import require_admin, verify_csrf
from ..catalog import clean_fields
from ..config import get_settings
from ..db import get_db
from ..models import (CatalogItem, Category, Group, OutboxMail, Person, SlaDefinition, Ticket, priority_for, utcnow)
from ..templating import flash, render
from .common import clean_email, int_or_none, read_form, text

router = APIRouter(prefix="/admin")


@router.get("")
def admin_home(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    stats = {
        "tickets": db.scalar(select(func.count()).select_from(Ticket)) or 0,
        "people": db.scalar(select(func.count()).select_from(Person)) or 0,
        "agents": db.scalar(select(func.count()).select_from(Person).where(Person.is_agent.is_(True))) or 0,
        "queued": db.scalar(select(func.count()).select_from(OutboxMail).where(OutboxMail.status == "queued")) or 0,
        "failed": db.scalar(select(func.count()).select_from(OutboxMail).where(OutboxMail.status == "failed")) or 0,
    }
    return render(request, "admin/home.html", {"stats": stats, "s": get_settings()})


# ------------------------------------------------------------------ settings


@router.get("/settings")
def settings_form(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    return render(request, "admin/settings.html", {"cfg": appsettings.all_settings(db),
                                                   "groups": db.scalars(select(Group).order_by(Group.name)).all()})


@router.post("/settings", dependencies=[Depends(verify_csrf)])
async def settings_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    form = await read_form(request)
    start, end = str(form.get("bh_start") or "09:00"), str(form.get("bh_end") or "17:00")
    if not re.match(r"^\d{2}:\d{2}$", start) or not re.match(r"^\d{2}:\d{2}$", end) or end <= start:
        flash(request, "Business hours: the end time must be after the start time.", "error")
        return RedirectResponse("/admin/settings", status_code=303)
    hol = [h.strip() for h in str(form.get("bh_holidays") or "").splitlines() if re.match(r"^\d{4}-\d{2}-\d{2}$", h.strip())]
    appsettings.put(db, "business_hours", {"days": sorted({int(d) for d in form.getlist("bh_days") if str(d).isdigit()
                                                           and 0 <= int(d) <= 6}),
                                           "start": start, "end": end, "holidays": hol})
    appsettings.put(db, "auto_close_days", max(0, min(90, int_or_none(form.get("auto_close_days")) or 0)))
    appsettings.put(db, "public_form", form.get("public_form") == "on")
    appsettings.put(db, "portal_title", text(form, "portal_title", 120) or "How can we help?")
    appsettings.put(db, "portal_intro", text(form, "portal_intro", 600))
    appsettings.put(db, "support_name", text(form, "support_name", 80) or get_settings().app_name)
    appsettings.put(db, "default_group_id", int_or_none(form.get("default_group_id")))
    db.commit()
    flash(request, "Settings saved. New business hours apply to SLA clocks from the next change on each ticket.")
    return RedirectResponse("/admin/settings", status_code=303)


# ------------------------------------------------------------------ groups + categories


@router.get("/groups")
def groups(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    agents = db.scalars(select(Person).where(Person.is_agent.is_(True)).order_by(Person.name)).all()
    return render(request, "admin/groups.html", {
        "groups": db.scalars(select(Group).order_by(Group.name)).all(), "agents": agents,
        "categories": db.scalars(select(Category).order_by(Category.sort, Category.name)).all()})


@router.post("/groups", dependencies=[Depends(verify_csrf)])
async def groups_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    form = await read_form(request)
    gid = int_or_none(form.get("id"))
    g = db.get(Group, gid) if gid else Group()
    name = text(form, "name", 120, True, "Name")
    clash = db.scalar(select(Group).where(func.lower(Group.name) == name.lower(), Group.id != (g.id or 0)))
    if clash:
        flash(request, f"There's already a group called {name}.", "error")
        return RedirectResponse("/admin/groups", status_code=303)
    g.name, g.description = name, text(form, "description", 1000)
    g.email = clean_email(form.get("email")) or ""
    g.active = form.get("active") == "on" or not gid
    ids = {int(x) for x in form.getlist("members") if str(x).isdigit()}
    g.members = list(db.scalars(select(Person).where(Person.id.in_(ids))).all()) if ids else []
    if not gid:
        db.add(g)
    db.commit()
    flash(request, f"Group {g.name} saved.")
    return RedirectResponse("/admin/groups", status_code=303)


@router.post("/categories", dependencies=[Depends(verify_csrf)])
async def categories_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    form = await read_form(request)
    cid = int_or_none(form.get("id"))
    c = db.get(Category, cid) if cid else Category()
    name = text(form, "name", 120, True, "Name")
    clash = db.scalar(select(Category).where(func.lower(Category.name) == name.lower(), Category.id != (c.id or 0)))
    if clash:
        flash(request, f"There's already a category called {name}.", "error")
        return RedirectResponse("/admin/groups#categories", status_code=303)
    c.name = name
    c.group_id = int_or_none(form.get("group_id"))
    c.sort = int_or_none(form.get("sort")) or 0
    c.active = form.get("active") == "on" or not cid
    if not cid:
        db.add(c)
    db.commit()
    flash(request, f"Category {c.name} saved.")
    return RedirectResponse("/admin/groups#categories", status_code=303)


# ------------------------------------------------------------------ catalog


@router.get("/catalog")
def catalog_list(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.scalars(select(CatalogItem).order_by(CatalogItem.section, CatalogItem.sort, CatalogItem.name)).all()
    return render(request, "admin/catalog.html", {"rows": rows})


@router.get("/catalog/new")
def catalog_new(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    return render(request, "admin/catalog_edit.html", {"item": None, "fields_json": "[]",
                                                       "groups": db.scalars(select(Group).order_by(Group.name)).all()})


@router.get("/catalog/{item_id}")
def catalog_edit(item_id: int, request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    item = db.get(CatalogItem, item_id)
    if item is None:
        raise HTTPException(404)
    return render(request, "admin/catalog_edit.html", {"item": item, "fields_json": json.dumps(item.fields),
                                                       "groups": db.scalars(select(Group).order_by(Group.name)).all()})


@router.post("/catalog/save", dependencies=[Depends(verify_csrf)])
async def catalog_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    form = await read_form(request)
    iid = int_or_none(form.get("id"))
    item = db.get(CatalogItem, iid) if iid else CatalogItem()
    name = text(form, "name", 150, True, "Name")
    slug = re.sub(r"[^a-z0-9]+", "-", (text(form, "slug", 80) or name).lower()).strip("-")[:80] or "item"
    clash = db.scalar(select(CatalogItem).where(CatalogItem.slug == slug, CatalogItem.id != (item.id or 0)))
    try:
        fields = clean_fields(json.loads(str(form.get("fields_json") or "[]")))
    except (ValueError, TypeError) as e:
        flash(request, f"Form fields: {e}", "error")
        return RedirectResponse(f"/admin/catalog/{iid}" if iid else "/admin/catalog/new", status_code=303)
    if clash:
        flash(request, f"Another item already uses the address /catalog/{slug}.", "error")
        return RedirectResponse(f"/admin/catalog/{iid}" if iid else "/admin/catalog/new", status_code=303)
    item.name, item.slug = name, slug
    item.summary = text(form, "summary", 300)
    item.description = text(form, "description", 20000)
    item.section = text(form, "section", 80) or "General"
    item.icon = text(form, "icon", 16)
    item.group_id = int_or_none(form.get("group_id"))
    item.public = form.get("public") == "on"
    item.active = form.get("active") == "on"
    u = int_or_none(form.get("default_urgency"))
    item.default_urgency = u if u in (1, 2, 3) else 3
    item.sort = int_or_none(form.get("sort")) or 0
    item.fields_json = json.dumps(fields)
    if not iid:
        db.add(item)
    db.commit()
    flash(request, f"{item.name} saved.")
    return RedirectResponse(f"/admin/catalog/{item.id}", status_code=303)


# ------------------------------------------------------------------ SLAs


@router.get("/slas")
def slas(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.scalars(select(SlaDefinition).order_by(SlaDefinition.priority, SlaDefinition.target.desc(),
                                                     SlaDefinition.kind)).all()
    bh = appsettings.get(db, "business_hours")
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    return render(request, "admin/slas.html", {"rows": rows, "bh": bh,
                                               "bh_days": ", ".join(names[d] for d in bh.get("days", []))})


@router.post("/slas", dependencies=[Depends(verify_csrf)])
async def slas_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    form = await read_form(request)
    sid = int_or_none(form.get("id"))
    d = db.get(SlaDefinition, sid) if sid else SlaDefinition()
    if form.get("action") == "delete" and sid:
        db.delete(d)
        db.commit()
        flash(request, "SLA removed. Clocks already running on tickets keep their target.")
        return RedirectResponse("/admin/slas", status_code=303)
    d.name = text(form, "name", 120, True, "Name")
    d.target = form.get("target") if form.get("target") in ("response", "resolution") else "resolution"
    d.kind = form.get("kind") if form.get("kind") in ("any", "incident", "request") else "any"
    p = int_or_none(form.get("priority"))
    d.priority = p if p in (0, 1, 2, 3, 4) else 0
    hours = form.get("hours")
    try:
        minutes = int(round(float(str(hours)) * 60))
    except (TypeError, ValueError):
        minutes = 0
    if minutes <= 0:
        flash(request, "The target time must be more than 0 hours.", "error")
        return RedirectResponse("/admin/slas", status_code=303)
    d.minutes = minutes
    d.schedule = form.get("schedule") if form.get("schedule") in ("business", "24x7") else "business"
    d.active = form.get("active") == "on" or not sid
    if not sid:
        db.add(d)
    db.commit()
    flash(request, f"{d.name} saved. It applies to new tickets and to tickets whose priority changes.")
    return RedirectResponse("/admin/slas", status_code=303)


# ------------------------------------------------------------------ people


@router.get("/people")
def people(request: Request, q: str = "", user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    stmt = select(Person)
    q = q.strip()
    if q:
        stmt = stmt.where(Person.matches(q))
    rows = db.scalars(stmt.order_by(Person.is_agent.desc(), Person.name).limit(300)).all()
    return render(request, "admin/people.html", {"rows": rows, "q": q, "s": get_settings()})


@router.post("/people/{pid}", dependencies=[Depends(verify_csrf)])
async def person_save(pid: int, request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    p = db.get(Person, pid)
    if p is None:
        raise HTTPException(404)
    form = await read_form(request)
    p.notify = form.get("notify") == "on"
    if p.id != user.id:
        p.is_active = form.get("is_active") == "on"
    name = text(form, "name", 200)
    if name:
        p.name = name
    db.commit()
    flash(request, f"{p.label} saved.")
    return RedirectResponse("/admin/people", status_code=303)


# ------------------------------------------------------------------ outbox + mail test


@router.get("/outbox")
def outbox(request: Request, status: str = "", user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    stmt = select(OutboxMail)
    if status:
        stmt = stmt.where(OutboxMail.status == status)
    rows = db.scalars(stmt.order_by(OutboxMail.id.desc()).limit(200)).all()
    return render(request, "admin/outbox.html", {"rows": rows, "status": status})


@router.post("/outbox/retry", dependencies=[Depends(verify_csrf)])
async def outbox_retry(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    n = 0
    for m in db.scalars(select(OutboxMail).where(OutboxMail.status == "failed")).all():
        m.status, m.attempts, m.next_try_at = "queued", 0, utcnow()
        n += 1
    db.commit()
    flash(request, f"{n} message(s) queued again.")
    return RedirectResponse("/admin/outbox", status_code=303)


@router.post("/mail-test", dependencies=[Depends(verify_csrf)])
async def mail_test(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    form = await read_form(request)
    to = clean_email(form.get("to")) or user.email
    err = mail.test_connection()
    if err:
        flash(request, f"SMTP check failed: {err}", "error")
        return RedirectResponse("/admin", status_code=303)
    mail.queue(db, to, f"{get_settings().app_name} test message", heading="It works",
               lines=["This is a test message from the admin page. If you can read it, outgoing mail is set up."],
               button_url=get_settings().base_url + "/admin", button_label="Back to admin")
    db.commit()
    sent = mail.send_due(db)
    flash(request, f"SMTP login OK. Test message {'sent' if sent else 'queued'} to {to}.")
    return RedirectResponse("/admin", status_code=303)


# ------------------------------------------------------------------ AI triage


_pull_state = {"running": False, "error": None}


@router.get("/ai")
def ai_page(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import triage
    from ..models import TicketTriage

    from .. import claude

    status = triage.server_status() if get_settings().ollama_url else None
    rows = db.scalars(select(TicketTriage).where(TicketTriage.status != "pending")
                      .order_by(TicketTriage.id.desc()).limit(25)).all()
    counts = dict(db.execute(select(TicketTriage.decision, func.count()).where(TicketTriage.status == "done")
                             .group_by(TicketTriage.decision)).all())
    pending = db.scalar(select(func.count()).select_from(TicketTriage).where(TicketTriage.status == "pending")) or 0
    done = sum(counts.values())
    times = sorted(r.duration_ms for r in rows if r.duration_ms)
    from ..models import AssistantReply

    asst = {"name": appsettings.get(db, "assistant_name"), "answers": appsettings.get(db, "assistant_answers"),
            "drafts": appsettings.get(db, "assistant_drafts"),
            "counts": dict(db.execute(select(AssistantReply.decision, func.count()).where(AssistantReply.status == "done")
                                      .group_by(AssistantReply.decision)).all())}
    return render(request, "admin/ai.html", {"asst": asst,
        "mode": triage.mode(db), "saved_mode": appsettings.get(db, "ai_mode"), "status": status, "rows": rows,
        "counts": counts, "done": done, "pending": pending, "pull": _pull_state, "busy": triage.gpu_busy(),
        "claude": claude.status(),
        "median_ms": times[len(times) // 2] if times else None, "s": get_settings(),
        "test": request.session.pop("ai_test", None)})


@router.post("/ai", dependencies=[Depends(verify_csrf)])
async def ai_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    form = await read_form(request)
    m = form.get("ai_mode")
    if m in ("off", "suggest", "auto"):
        appsettings.put(db, "ai_mode", m)
        db.commit()
        flash(request, {"off": "AI triage is off.", "suggest": "AI suggestions are on; agents apply them.",
                        "auto": "AI triage applies itself to new, untouched tickets."}[m])
    return RedirectResponse("/admin/ai", status_code=303)


@router.post("/ai/assistant", dependencies=[Depends(verify_csrf)])
async def ai_assistant_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import assistant

    form = await read_form(request)
    nm = " ".join(str(form.get("assistant_name") or "").split())[:60]
    appsettings.put(db, "assistant_name", nm or "Rocky")
    appsettings.put(db, "assistant_answers", form.get("assistant_answers") == "on")
    appsettings.put(db, "assistant_drafts", form.get("assistant_drafts") == "on")
    assistant.bot(db)  # rename its account so past replies show the new name too
    db.commit()
    flash(request, "Assistant settings saved.")
    return RedirectResponse("/admin/ai#assistant", status_code=303)


@router.get("/checks")
def checks_page(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    """Rocky's nightly and weekly server checks, and the servers they run on (split from the AI page, 2026-11-29)."""
    from datetime import datetime as _dt

    from .. import assistant, ops

    opsx = None
    if ops.enabled():
        site_map = ops.sites(refresh=True)
        opsx = {"ping": ops.ping_all(), "auto": appsettings.get(db, "ops_auto_checks"),
                "sites": {tg: sorted(k for k, v in site_map.items() if v["target"] == tg) for tg in ops.targets()}}
    mon = {k: appsettings.get(db, f"monitor_{k}") for k in ("enabled", "time", "checks", "ignore", "last", "first_look")}
    mon["claude"] = claude.configured()
    wk = {k: appsettings.get(db, f"weekly_{k}") for k in ("enabled", "day", "time", "last")}

    def at(last):  # summaries store naive UTC ISO times; the `local` filter shows them in the app's time zone
        try:
            return _dt.fromisoformat(last["at"]) if last else None
        except (KeyError, TypeError, ValueError):
            return None

    return render(request, "admin/checks.html", {"ops": opsx, "mon": mon, "wk": wk, "DAYS": weekly.DAYS,
                                                 "mon_at": at(mon["last"]), "wk_at": at(wk["last"]),
                                                 "mon_split": weekly.split_items(mon["last"] or {}),
                                                 "wk_split": weekly.split_items(wk["last"] or {}),
                                                 "bot": assistant.name(db)})


@router.post("/ai/monitor", dependencies=[Depends(verify_csrf)])
async def ai_monitor_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    import re as _re

    form = await read_form(request)
    tm = str(form.get("monitor_time") or "05:30")
    appsettings.put(db, "monitor_enabled", form.get("monitor_enabled") == "on")
    appsettings.put(db, "monitor_first_look", form.get("monitor_first_look") == "on")
    appsettings.put(db, "monitor_time", tm if _re.match(r"^([01]\d|2[0-3]):[0-5]\d$", tm) else "05:30")
    appsettings.put(db, "monitor_checks", [c for c in form.getlist("monitor_checks") if c in ("server", "containers", "sites")])
    appsettings.put(db, "monitor_ignore", ", ".join(x.strip() for x in str(form.get("monitor_ignore") or "").split(",")
                                                    if _re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", x.strip()))[:1000])
    db.commit()
    flash(request, "Nightly check settings saved.")
    return RedirectResponse("/admin/checks#monitor", status_code=303)


@router.post("/ai/monitor/run", dependencies=[Depends(verify_csrf)])
async def ai_monitor_run(request: Request, user: Person = Depends(require_admin)):
    import threading

    from .. import monitor

    threading.Thread(target=monitor.run, kwargs={"confirm_after": 0, "by": user.label}, daemon=True).start()
    flash(request, "Nightly check started. It takes a few seconds; refresh to see the result.")
    return RedirectResponse("/admin/checks#monitor", status_code=303)


@router.post("/ai/weekly", dependencies=[Depends(verify_csrf)])
async def ai_weekly_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    import re as _re

    form = await read_form(request)
    tm = str(form.get("weekly_time") or "06:30")
    day = str(form.get("weekly_day") or "6")
    appsettings.put(db, "weekly_enabled", form.get("weekly_enabled") == "on")
    appsettings.put(db, "weekly_time", tm if _re.match(r"^([01]\d|2[0-3]):[0-5]\d$", tm) else "06:30")
    appsettings.put(db, "weekly_day", int(day) if day in {str(i) for i in range(7)} else 6)
    db.commit()
    flash(request, "Weekly check settings saved.")
    return RedirectResponse("/admin/checks#weekly", status_code=303)


@router.post("/ai/weekly/run", dependencies=[Depends(verify_csrf)])
async def ai_weekly_run(request: Request, user: Person = Depends(require_admin)):
    import threading

    threading.Thread(target=weekly.run, kwargs={"by": user.label}, daemon=True).start()
    flash(request, "Weekly check started. It takes about a minute; the report is emailed to admins and shown here.")
    return RedirectResponse("/admin/checks#weekly", status_code=303)


@router.post("/ai/ops", dependencies=[Depends(verify_csrf)])
async def ai_ops_save(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    form = await read_form(request)
    appsettings.put(db, "ops_auto_checks", form.get("ops_auto_checks") == "on")
    db.commit()
    flash(request, "Saved.")
    return RedirectResponse("/admin/checks#ops", status_code=303)


@router.post("/ai/test", dependencies=[Depends(verify_csrf)])
async def ai_test(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    import asyncio

    from .. import triage
    from ..models import Category, Group, Ticket

    form = await read_form(request)
    t = Ticket(number="TEST", kind="request" if form.get("kind") == "request" else "incident",
               title=text(form, "title", 200, True, "Title"), description=text(form, "description", 4000),
               impact=3, urgency=3, access_salt="-")
    opts = triage.options(db)
    try:
        # the model's name is remembered per thread, so read it in the thread that asked
        (sug, ms), model = await asyncio.to_thread(
            lambda: (triage.ask_model(opts, triage.ticket_text(t)), triage.last_model()))
        cat = db.get(Category, sug["category_id"]) if sug["category_id"] else None
        grp = db.get(Group, sug["group_id"])
        request.session["ai_test"] = {"title": t.title, "ok": True, "ms": ms, "model": model, "category": cat.name if cat else "No match",
                                      "group": grp.name, "impact": sug["impact"], "urgency": sug["urgency"],
                                      "priority": priority_for(sug["impact"], sug["urgency"]), "reason": sug["reason"]}
    except triage.TriageError as e:
        request.session["ai_test"] = {"title": t.title, "ok": False, "error": str(e)}
    return RedirectResponse("/admin/ai#test", status_code=303)


@router.post("/ai/pull", dependencies=[Depends(verify_csrf)])
async def ai_pull(request: Request, user: Person = Depends(require_admin)):
    import threading

    from .. import triage

    if not _pull_state["running"]:
        def go():
            _pull_state.update(running=True, error=None)
            _pull_state["error"] = triage.pull_model()
            _pull_state["running"] = False
        threading.Thread(target=go, daemon=True).start()
    flash(request, "Downloading the model. This can take a few minutes; refresh to check.")
    return RedirectResponse("/admin/ai", status_code=303)


@router.post("/ai/backfill", dependencies=[Depends(verify_csrf)])
async def ai_backfill(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import triage
    from ..models import OPEN_STATES, TicketTriage

    if not triage.enabled(db):
        raise HTTPException(400, "AI triage is off.")
    have = select(TicketTriage.ticket_id)
    rows = db.scalars(select(Ticket).where(Ticket.state.in_(OPEN_STATES), Ticket.id.not_in(have),
                                       Ticket.source != "monitor")).all()  # the checks set those by fixed rules
    for t in rows:
        triage.enqueue(db, t)
    db.commit()
    flash(request, f"{len(rows)} open ticket(s) queued for a suggestion.")
    return RedirectResponse("/admin/ai", status_code=303)


# ------------------------------------------------------------------ backups


@router.get("/backups")
def backups(request: Request, user: Person = Depends(require_admin)):
    try:
        rows = backup.list_backups()
        err = None
    except backup.BackupError as e:
        rows, err = [], str(e)
    return render(request, "admin/backups.html", {"rows": rows, "err": err, "s": get_settings()})


@router.post("/backups/run", dependencies=[Depends(verify_csrf)])
async def backup_run(request: Request, user: Person = Depends(require_admin)):
    try:
        p = backup.run_backup()
        flash(request, f"Backup written: {p.name}")
    except backup.BackupError as e:
        flash(request, str(e), "error")
    return RedirectResponse("/admin/backups", status_code=303)


@router.get("/backups/{name}")
def backup_download(name: str, user: Person = Depends(require_admin)):
    p = backup.path_for(name)
    if p is None:
        raise HTTPException(404)
    return FileResponse(p, filename=name, media_type="application/gzip")
