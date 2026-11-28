"""Project tracker: projects, tasks (with or without a project), links to tickets."""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from .. import files, mail, tickets
from ..auth import require_agent, verify_csrf
from ..config import get_settings
from ..db import get_db
from ..models import (PROJECT_OPEN, PROJECT_STATES, TASK_OPEN, TASK_STATES, Activity, Comment, Person, Project,
                      Task, Ticket, utcnow)
from ..templating import flash, render, today_local
from .common import int_or_none, read_form, text

router = APIRouter()


def _date(v) -> date | None:
    try:
        return date.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


def _project(db: Session, number: str) -> Project:
    p = db.scalar(select(Project).where(Project.number == number.upper()))
    if p is None:
        raise HTTPException(404, "Project not found.")
    return p


def _task(db: Session, number: str) -> Task:
    t = db.scalar(select(Task).where(Task.number == number.upper()))
    if t is None:
        raise HTTPException(404, "Task not found.")
    return t


def progress(p: Project) -> dict:
    live = [t for t in p.tasks if t.state != "cancelled"]
    done = sum(1 for t in live if t.state == "done")
    return {"done": done, "total": len(live), "pct": int(done * 100 / len(live)) if live else 0}


def _notify_task(db: Session, task: Task, actor: Person) -> None:
    a = task.assignee
    if a and a.id != actor.id and a.email and a.notify:
        url = f"{get_settings().base_url}/tasks/{task.number}"
        facts = [("Task", f"{task.number} {task.title}")]
        if task.project:
            facts.append(("Project", f"{task.project.number} {task.project.name}"))
        if task.due_date:
            facts.append(("Due", task.due_date.strftime("%b %-d, %Y")))
        mail.queue(db, a.email, f"[{task.number}] Assigned to you: {task.title}",
                   heading=f"{actor.label} assigned you a task", facts=facts, quote=task.description or None,
                   button_url=url, button_label="Open task")


# ------------------------------------------------------------------ projects


@router.get("/projects")
def project_list(request: Request, show: str = "open", user: Person = Depends(require_agent),
                 db: Session = Depends(get_db)):
    stmt = select(Project).options(selectinload(Project.tasks), selectinload(Project.owner))
    if show == "open":
        stmt = stmt.where(Project.state.in_(PROJECT_OPEN))
    rows = db.scalars(stmt.order_by(Project.state != "active", Project.due_date.is_(None), Project.due_date,
                                    Project.name)).all()
    return render(request, "projects.html", {"rows": [(p, progress(p)) for p in rows], "show": show,
                                             "today": today_local()})


@router.get("/projects/new")
def project_new(request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    return render(request, "project_edit.html", {"p": None, "agents": tickets.agents(db)})


def _apply_project(p: Project, form, actor: Person) -> list[str]:
    changes = []
    name = text(form, "name", 200, True, "Name")
    st = form.get("state") if form.get("state") in PROJECT_STATES else p.state or "active"
    new = {"name": name, "description": text(form, "description", 100000), "state": st,
           "owner_id": int_or_none(form.get("owner_id")), "start_date": _date(form.get("start_date")),
           "due_date": _date(form.get("due_date"))}
    for k, v in new.items():
        if getattr(p, k) != v:
            if p.id:
                changes.append(f"{k.replace('_', ' ').capitalize()} changed" if k in ("description", "owner_id")
                               else f"{k.replace('_', ' ').capitalize()}: {getattr(p, k) or '(none)'} → {v or '(none)'}")
            setattr(p, k, v)
    if p.state == "done" and not p.completed_at:
        p.completed_at = utcnow()
    elif p.state != "done":
        p.completed_at = None
    p.updated_at = utcnow()
    return changes


@router.post("/projects/new", dependencies=[Depends(verify_csrf)])
async def project_create(request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    form = await read_form(request)
    p = Project(number=tickets.next_number(db, "PRJ"), state="active", owner_id=user.id)
    _apply_project(p, form, user)
    db.add(p)
    db.flush()
    tickets.log(db, user, "Project created", project=p)
    db.commit()
    flash(request, f"{p.number} created. Add some tasks.")
    return RedirectResponse(f"/projects/{p.number}", status_code=303)


@router.get("/projects/{number}")
def project_view(number: str, request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    p = _project(db, number)
    groups = {s: [t for t in p.tasks if t.state == s] for s in TASK_STATES}
    events = db.scalars(select(Activity).where(Activity.project_id == p.id).order_by(Activity.id.desc())
                        .limit(30)).all()
    return render(request, "project.html", {"p": p, "groups": groups, "prog": progress(p), "events": events,
                                            "agents": tickets.agents(db), "today": today_local()})


@router.get("/projects/{number}/edit")
def project_edit(number: str, request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    return render(request, "project_edit.html", {"p": _project(db, number), "agents": tickets.agents(db)})


@router.post("/projects/{number}/edit", dependencies=[Depends(verify_csrf)])
async def project_save(number: str, request: Request, user: Person = Depends(require_agent),
                       db: Session = Depends(get_db)):
    p = _project(db, number)
    form = await read_form(request)
    ch = _apply_project(p, form, user)
    if ch:
        tickets.log(db, user, "; ".join(ch), project=p)
    db.commit()
    flash(request, "Project saved.")
    return RedirectResponse(f"/projects/{p.number}", status_code=303)


# ------------------------------------------------------------------ tasks


@router.get("/tasks")
def task_list(request: Request, who: str = "me", state: str = "open", project: str = "",
              user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    stmt = select(Task).options(selectinload(Task.project), selectinload(Task.assignee), selectinload(Task.ticket))
    if who == "me":
        stmt = stmt.where(Task.assignee_id == user.id)
    elif who == "none":
        stmt = stmt.where(Task.assignee_id.is_(None))
    elif who.isdigit():
        stmt = stmt.where(Task.assignee_id == int(who))
    if state == "open":
        stmt = stmt.where(Task.state.in_(TASK_OPEN))
    elif state in TASK_STATES:
        stmt = stmt.where(Task.state == state)
    if project == "none":
        stmt = stmt.where(Task.project_id.is_(None))
    elif project.isdigit():
        stmt = stmt.where(Task.project_id == int(project))
    rows = db.scalars(stmt.order_by(Task.due_date.is_(None), Task.due_date, Task.priority, Task.id).limit(500)).all()
    projects = db.scalars(select(Project).where(Project.state.in_(PROJECT_OPEN)).order_by(Project.name)).all()
    return render(request, "tasks.html", {"rows": rows, "f": {"who": who, "state": state, "project": project},
                                          "agents": tickets.agents(db), "projects": projects,
                                          "today": today_local()})


def _apply_task(db: Session, task: Task, form) -> list[str]:
    changes = []
    st = form.get("state") if form.get("state") in TASK_STATES else (task.state or "todo")
    prio = int_or_none(form.get("priority"))
    new = {
        "title": text(form, "title", 200, True, "Title"),
        "description": text(form, "description", 50000) if "description" in form else task.description,
        "state": st,
        "priority": prio if prio in (1, 2, 3, 4) else (task.priority or 3),
        "assignee_id": int_or_none(form.get("assignee_id")),
        "due_date": _date(form.get("due_date")),
    }
    if "project_id" in form:
        pid = int_or_none(form.get("project_id"))
        new["project_id"] = pid if pid and db.get(Project, pid) else None
    if "ticket_number" in form:
        num = str(form.get("ticket_number") or "").strip().upper()
        tk = db.scalar(select(Ticket).where(Ticket.number == num)) if num else None
        new["ticket_id"] = tk.id if tk else None
    for k, v in new.items():
        if getattr(task, k) != v:
            if task.id:
                if k in ("description",):
                    changes.append("Description changed")
                elif k == "assignee_id":
                    a = db.get(Person, v) if v else None
                    changes.append(f"Assigned to {a.label}" if a else "Unassigned")
                elif k == "state":
                    changes.append(f"State: {TASK_STATES.get(task.state)} → {TASK_STATES.get(v)}")
                elif k in ("project_id", "ticket_id"):
                    changes.append(f"{'Project' if k == 'project_id' else 'Ticket'} link changed")
                else:
                    changes.append(f"{k.replace('_', ' ').capitalize()}: {getattr(task, k) or '(none)'} → {v or '(none)'}")
            setattr(task, k, v)
    if task.state == "done" and not task.completed_at:
        task.completed_at = utcnow()
    elif task.state != "done":
        task.completed_at = None
    task.updated_at = utcnow()
    return changes


@router.get("/tasks/new")
def task_new(request: Request, project: str = "", ticket: str = "", user: Person = Depends(require_agent),
             db: Session = Depends(get_db)):
    p = db.scalar(select(Project).where(Project.number == project.upper())) if project else None
    tk = db.scalar(select(Ticket).where(Ticket.number == ticket.upper())) if ticket else None
    projects = db.scalars(select(Project).where(Project.state.in_(PROJECT_OPEN)).order_by(Project.name)).all()
    return render(request, "task_edit.html", {"task": None, "project": p or (tk.project if tk else None),
                                              "ticket": tk, "agents": tickets.agents(db), "projects": projects})


@router.post("/tasks/new", dependencies=[Depends(verify_csrf)])
async def task_create(request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    form = await read_form(request)
    task = Task(number=tickets.next_number(db, "TASK"), created_by_id=user.id, state="todo")
    _apply_task(db, task, form)
    if "assignee_id" not in form:
        task.assignee_id = user.id
    if task.project_id:
        last = max([t.sort for t in db.get(Project, task.project_id).tasks] or [0])
        task.sort = last + 1
    db.add(task)
    db.flush()
    tickets.log(db, user, "Task created", task=task)
    if task.project_id:
        tickets.log(db, user, f"Task {task.number} added: {task.title}", project=db.get(Project, task.project_id))
    if task.ticket_id:
        tickets.log(db, user, f"Task {task.number} created: {task.title}", ticket=db.get(Ticket, task.ticket_id))
    db.refresh(task)
    _notify_task(db, task, user)
    db.commit()
    back = form.get("back")
    flash(request, f"{task.number} added.")
    if back and str(back).startswith("/") and not str(back).startswith("//"):
        return RedirectResponse(str(back), status_code=303)
    return RedirectResponse(f"/tasks/{task.number}", status_code=303)


@router.get("/tasks/{number}")
def task_view(number: str, request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    task = _task(db, number)
    events = db.scalars(select(Activity).where(Activity.task_id == task.id).order_by(Activity.id)).all()
    timeline = sorted([("comment", c.created_at, c) for c in task.comments] +
                      [("event", e.created_at, e) for e in events], key=lambda x: x[1])
    projects = db.scalars(select(Project).where(or_(Project.state.in_(PROJECT_OPEN), Project.id == task.project_id))
                          .order_by(Project.name)).all()
    return render(request, "task.html", {"task": task, "timeline": timeline, "agents": tickets.agents(db),
                                         "projects": projects, "today": today_local()})


@router.post("/tasks/{number}/edit", dependencies=[Depends(verify_csrf)])
async def task_save(number: str, request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    task = _task(db, number)
    form = await read_form(request)
    old_assignee = task.assignee_id
    ch = _apply_task(db, task, form)
    if ch:
        tickets.log(db, user, "; ".join(ch), task=task)
    db.flush()
    db.refresh(task)
    if task.assignee_id != old_assignee:
        _notify_task(db, task, user)
    db.commit()
    flash(request, "Task saved.")
    back = form.get("back")
    if back and str(back).startswith("/") and not str(back).startswith("//"):
        return RedirectResponse(str(back), status_code=303)
    return RedirectResponse(f"/tasks/{task.number}", status_code=303)


@router.post("/tasks/{number}/state", dependencies=[Depends(verify_csrf)])
async def task_state(number: str, request: Request, user: Person = Depends(require_agent),
                     db: Session = Depends(get_db)):
    """One-click state change from lists (e.g. the checkbox)."""
    task = _task(db, number)
    form = await read_form(request)
    st = form.get("state")
    if st in TASK_STATES and st != task.state:
        tickets.log(db, user, f"State: {TASK_STATES[task.state]} → {TASK_STATES[st]}", task=task)
        task.state = st
        task.completed_at = utcnow() if st == "done" else None
        task.updated_at = utcnow()
        db.commit()
    back = str(form.get("back") or f"/tasks/{task.number}")
    return RedirectResponse(back if back.startswith("/") and not back.startswith("//") else "/tasks", status_code=303)


@router.post("/tasks/{number}/note", dependencies=[Depends(verify_csrf)])
async def task_note(number: str, request: Request, user: Person = Depends(require_agent), db: Session = Depends(get_db)):
    task = _task(db, number)
    form = await read_form(request)
    body = text(form, "body", 50000)
    uploads = [f for f in form.getlist("files") if getattr(f, "filename", "")]
    if body or uploads:
        c = Comment(task_id=task.id, author_id=user.id, body=body or "(attached files)", internal=True)
        db.add(c)
        db.flush()
        await files.save_uploads(db, uploads, uploader_id=user.id, task_id=task.id, comment_id=c.id, internal=True)
        task.updated_at = utcnow()
        db.commit()
    return RedirectResponse(f"/tasks/{task.number}", status_code=303)
