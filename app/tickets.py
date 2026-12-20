"""Ticket workflow: numbering, requester links, changes with an activity trail, comments, notifications."""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import appsettings, mail, sla
from .config import get_settings
from .models import (DONE_STATES, HOLD_REASONS, KIND_PREFIX, LEVELS, PRIORITIES, RESOLUTION_CODES, STATES,
                     Activity, Category, Comment, Counter, Group, Person, Ticket, priority_for, utcnow)


# ------------------------------------------------------------------ numbers + links


def next_number(db: Session, prefix: str) -> str:
    c = db.get(Counter, prefix)
    if c is None:
        c = Counter(prefix=prefix, value=1000)
        db.add(c)
        db.flush()
    c.value += 1
    db.flush()
    return f"{prefix}{c.value:07d}"


def access_token(t: Ticket) -> str:
    key = get_settings().secret_key.encode()
    return hmac.new(key, f"ticket:{t.id}:{t.access_salt}".encode(), hashlib.sha256).hexdigest()[:40]


def check_token(t: Ticket, token: str | None) -> bool:
    return bool(token) and hmac.compare_digest(access_token(t), str(token))


def grant_key(t: Ticket) -> str:
    """Kept in the session of a browser that opened the requester link; a replaced link (new salt) ends it too."""
    key = get_settings().secret_key.encode()
    return hmac.new(key, f"grant:{t.id}:{t.access_salt}".encode(), hashlib.sha256).hexdigest()[:8]


def requester_link(t: Ticket) -> str:
    return f"{get_settings().base_url}/t/{t.number}?k={access_token(t)}"


def agent_link(t: Ticket) -> str:
    return f"{get_settings().base_url}/tickets/{t.number}"


def rotate_link(t: Ticket) -> None:
    t.access_salt = secrets.token_hex(16)


# ------------------------------------------------------------------ people


def person_for_email(db: Session, email: str, name: str = "") -> Person:
    email = email.strip().lower()
    p = db.scalar(select(Person).where(func.lower(Person.email) == email))
    if p is None:
        p = Person(email=email, name=name.strip()[:200])
        db.add(p)
        db.flush()
    elif name and not p.name:
        p.name = name.strip()[:200]
    return p


def agents(db: Session) -> list[Person]:
    return list(db.scalars(select(Person).where(Person.is_agent.is_(True), Person.is_active.is_(True))
                           .order_by(Person.name)).all())


def admins(db: Session) -> list[Person]:
    return list(db.scalars(select(Person).where(Person.is_admin.is_(True), Person.is_active.is_(True))).all())


def default_group(db: Session) -> Group | None:
    gid = appsettings.get(db, "default_group_id")
    g = db.get(Group, gid) if gid else None
    if g is None or not g.active:
        g = db.scalar(select(Group).where(Group.active.is_(True)).order_by(Group.id))
    return g


# ------------------------------------------------------------------ activity


def log(db: Session, actor: Person | None, text: str, *, ticket: Ticket | None = None, task=None,
        project=None, at: datetime | None = None) -> None:
    db.add(Activity(actor_id=actor.id if actor else None, text=text[:2000],
                    ticket_id=ticket.id if ticket else None, task_id=task.id if task else None,
                    project_id=project.id if project else None, created_at=at or utcnow()))


# ------------------------------------------------------------------ create


def create(db: Session, *, kind: str, title: str, description: str, requester: Person,
           opened_by: Person | None, source: str, impact: int = 3, urgency: int = 3,
           category: Category | None = None, catalog_item=None, variables: list[dict] | None = None,
           group: Group | None = None, assignee: Person | None = None, notify: bool = True) -> Ticket:
    import json

    if kind not in KIND_PREFIX:
        raise ValueError("bad kind")
    impact = impact if impact in LEVELS else 3
    urgency = urgency if urgency in LEVELS else 3
    if group is None:
        group = (catalog_item.group if catalog_item is not None and catalog_item.group else None) or \
                (category.group if category is not None and category.group else None) or default_group(db)
    t = Ticket(number=next_number(db, KIND_PREFIX[kind]), kind=kind, title=title.strip()[:200],
               description=description.strip(), requester_id=requester.id,
               opened_by_id=opened_by.id if opened_by else None, source=source, impact=impact, urgency=urgency,
               priority=priority_for(impact, urgency), category_id=category.id if category else None,
               catalog_item_id=catalog_item.id if catalog_item is not None else None,
               variables_json=json.dumps(variables or []), group_id=group.id if group else None,
               assignee_id=assignee.id if assignee else None, state="new", access_salt=secrets.token_hex(16))
    db.add(t)
    db.flush()
    db.refresh(t)
    who = opened_by.label if opened_by else requester.label
    log(db, opened_by or requester, f"Opened by {who} ({source})", ticket=t)
    sla.sync(db, t)
    from . import triage  # (imports this module)

    ai = source in ("public", "portal") and triage.enabled(db)
    hold_agents = ai and notify and triage.mode(db) == "auto"  # auto mode emails agents after triage
    if notify:
        notify_created(db, t, opened_by, agents=not hold_agents)
    if ai:
        triage.enqueue(db, t, notify_agents_later=hold_agents)
    return t


# ------------------------------------------------------------------ change


def _label(field: str, v) -> str:
    if v in (None, ""):
        return "(none)"
    return {
        "state": STATES, "impact": LEVELS, "urgency": LEVELS, "priority": PRIORITIES,
        "hold_reason": HOLD_REASONS, "resolution_code": RESOLUTION_CODES,
    }.get(field, {}).get(v, str(v))


def apply(db: Session, t: Ticket, actor: Person | None, changes: dict, now: datetime | None = None,
          notify: bool = True) -> list[str]:
    """Apply field changes (only real changes are logged). Returns the human-readable change list.
    Supported keys: state, hold_reason, impact, urgency, group_id, assignee_id, category_id, project_id,
    resolution_code, resolution_notes, title, kind, watch_list."""
    now = now or utcnow()
    old = {k: getattr(t, k) for k in ("state", "assignee_id", "group_id", "priority", "hold_reason")}
    out: list[str] = []
    for k, v in changes.items():
        cur = getattr(t, k)
        if v == cur:
            continue
        setattr(t, k, v)
        if k in ("assignee_id", "group_id", "category_id", "project_id"):
            continue  # described below with names
        if k == "resolution_notes" or k == "title" or k == "watch_list":
            out.append(f"{k.replace('_', ' ').capitalize()} updated")
        else:
            out.append(f"{k.replace('_', ' ').capitalize()}: {_label(k, cur)} → {_label(k, v)}")

    t.priority = priority_for(t.impact, t.urgency)
    if t.priority != old["priority"]:
        out.append(f"Priority: {_label('priority', old['priority'])} → {_label('priority', t.priority)}")
    if t.state != "on_hold":
        t.hold_reason = ""

    if t.assignee_id != old["assignee_id"]:
        a = db.get(Person, t.assignee_id) if t.assignee_id else None
        out.append(f"Assigned to {a.label}" if a else "Unassigned")
        if a and t.state == "new":
            t.state = "in_progress"
            out.append("State: New → In progress")
    if t.group_id != old["group_id"]:
        g = db.get(Group, t.group_id) if t.group_id else None
        out.append(f"Group: {g.name if g else '(none)'}")
    if t.state != old["state"]:
        if t.state == "resolved":
            t.resolved_at = now
            if not t.resolution_code:
                t.resolution_code = "solved" if t.kind == "incident" else "fulfilled"
        if t.state == "closed":
            t.closed_at = now
            t.resolved_at = t.resolved_at or now
        if t.state in ("new", "in_progress", "on_hold"):
            t.resolved_at = None
            t.closed_at = None
        if t.state == "cancelled":
            t.closed_at = now
        if actor and actor.is_agent and t.state in ("in_progress", "on_hold", "resolved") \
                and t.first_response_at is None:
            t.first_response_at = now

    if out:
        t.updated_at = now
        log(db, actor, "; ".join(out), ticket=t, at=now)
    db.flush()
    db.expire(t, ["assignee", "group", "category", "project"])  # reload relationships after FK changes
    sla.sync(db, t, now)

    # notifications for the change itself
    if not notify:
        return out
    if t.assignee_id != old["assignee_id"] and t.assignee_id and (not actor or t.assignee_id != actor.id):
        notify_assigned(db, t, actor)
    elif t.group_id != old["group_id"] and not t.assignee_id:
        notify_group(db, t, actor, f"{t.number} was sent to your group", [f"{t.title}"])
    return out


def add_comment(db: Session, t: Ticket, author: Person | None, body: str, *, internal: bool,
                now: datetime | None = None) -> Comment:
    now = now or utcnow()
    c = Comment(ticket_id=t.id, author_id=author.id if author else None, body=body.strip(), internal=internal,
                created_at=now)
    db.add(c)
    t.updated_at = now
    is_agent = bool(author and author.is_agent)
    if is_agent and not internal and t.first_response_at is None:
        t.first_response_at = now
    db.flush()
    sla.sync(db, t, now)
    return c


def requester_can_reopen(t: Ticket) -> bool:
    return t.state == "resolved"


# ------------------------------------------------------------------ notifications


def _agent_recipients(db: Session, t: Ticket, actor: Person | None) -> list[str]:
    people: list[Person] = []
    extra: list[str] = []
    if t.assignee is not None:
        people = [t.assignee]
    elif t.group is not None:
        people = [m for m in t.group.members if m.is_active and m.is_agent]
        if t.group.email:
            extra = [t.group.email]
    if not people and not extra:
        people = admins(db)
    out = []
    for p in people:
        if p.notify and p.email and (actor is None or p.id != actor.id):
            out.append(p.email)
    return sorted(set(out + [e.lower() for e in extra]))


def _requester_recipients(t: Ticket, actor: Person | None) -> list[str]:
    out = []
    r = t.requester
    if r and r.email and r.notify and (actor is None or r.id != actor.id):
        out.append(r.email.lower())
    for w in t.watchers:
        if actor is None or (actor.email or "").lower() != w:
            out.append(w)
    return sorted(set(out))


def _facts(t: Ticket) -> list[tuple[str, str]]:
    f = [("Number", t.number), ("Title", t.title), ("State", STATES.get(t.state, t.state)),
         ("Priority", PRIORITIES.get(t.priority, str(t.priority)))]
    if t.group:
        f.append(("Group", t.group.name))
    if t.assignee:
        f.append(("Assigned to", t.assignee.label))
    return f


def notify_created(db: Session, t: Ticket, actor: Person | None, requester: bool = True,
                   agents: bool = True) -> None:
    kind = "request" if t.kind == "request" else "incident"
    greeting = f"Hello {t.requester.name.split()[0]}," if t.requester and t.requester.name else "Hello,"
    for to in (_requester_recipients(t, None) if requester else []):
        mail.queue(db, to, f"[{t.number}] Received: {t.title}",
                   heading=f"Your {kind} {t.number} has been received",
                   lines=[greeting,
                          f"Your {kind} has been logged as {t.number}. You will be notified by email when it is "
                          "updated or resolved.",
                          "Use the link below to view the ticket, add information or attachments, or cancel it. "
                          "The link is private to this ticket; keep this email for reference."],
                   facts=_facts(t), button_url=requester_link(t), button_label=f"View {t.number}",
                   ticket_id=t.id)
    for to in (_agent_recipients(db, t, actor) if agents else []):
        mail.queue(db, to, f"[{t.number}] New {t.kind}: {t.title}", heading=f"New {t.kind} {t.number}",
                   lines=[f"From {t.requester.label}" + (f" <{t.requester.email}>" if t.requester.email else "")],
                   quote=t.description[:4000] or None, facts=_facts(t), button_url=agent_link(t),
                   button_label="Open ticket", ticket_id=t.id)


def notify_assigned(db: Session, t: Ticket, actor: Person | None) -> None:
    a = t.assignee
    if a and a.email and a.notify:
        mail.queue(db, a.email, f"[{t.number}] Assigned to you: {t.title}", heading=f"{t.number} is assigned to you",
                   lines=[f"{actor.label if actor else 'TicketTaker'} assigned this {t.kind} to you."],
                   facts=_facts(t), button_url=agent_link(t), button_label="Open ticket", ticket_id=t.id)


def notify_group(db: Session, t: Ticket, actor: Person | None, heading: str, lines: list[str]) -> None:
    for to in _agent_recipients(db, t, actor):
        mail.queue(db, to, f"[{t.number}] {heading}", heading=heading, lines=lines, facts=_facts(t),
                   button_url=agent_link(t), button_label="Open ticket", ticket_id=t.id)


def notify_public_update(db: Session, t: Ticket, actor: Person, comment: Comment | None, heading: str,
                         lines: list[str] | None = None) -> None:
    """Agent → requester (+ watchers)."""
    for to in _requester_recipients(t, actor):
        mail.queue(db, to, f"[{t.number}] {heading}", heading=heading, lines=lines or [],
                   quote=comment.body if comment else None, quote_by=actor.label if comment else None,
                   facts=_facts(t), button_url=requester_link(t),
                   button_label="Reply or view", ticket_id=t.id)


def notify_requester_update(db: Session, t: Ticket, actor: Person, comment: Comment | None, heading: str) -> None:
    """Requester → agents."""
    for to in _agent_recipients(db, t, actor):
        mail.queue(db, to, f"[{t.number}] {heading}", heading=heading,
                   quote=comment.body if comment else None, quote_by=actor.label if comment else None,
                   facts=_facts(t), button_url=agent_link(t), button_label="Open ticket", ticket_id=t.id)


def notify_sla(db: Session, s, event: str) -> None:
    t = s.ticket
    target = "first response" if s.target == "response" else "resolution"
    if event == "warn":
        heading = f"{t.number}: {target} SLA is 75% used"
        recips = _agent_recipients(db, t, None)
    else:
        heading = f"{t.number}: {target} SLA breached"
        recips = sorted(set(_agent_recipients(db, t, None) + [a.email for a in admins(db) if a.email and a.notify]))
    for to in recips:
        mail.queue(db, to, f"[{t.number}] {heading}", heading=heading,
                   lines=[f"SLA: {s.name}. " + ("Due " + fmt_local(s.due_at) if s.due_at else "")],
                   facts=_facts(t), button_url=agent_link(t), button_label="Open ticket", ticket_id=t.id)


def fmt_local(dt: datetime | None) -> str:
    if dt is None:
        return ""
    from datetime import timezone
    return dt.replace(tzinfo=timezone.utc).astimezone(get_settings().tz).strftime("%a %b %-d, %-I:%M %p")


# ------------------------------------------------------------------ housekeeping


def auto_close(db: Session, now: datetime | None = None) -> int:
    now = now or utcnow()
    days = int(appsettings.get(db, "auto_close_days") or 0)
    if days <= 0:
        return 0
    cutoff = now - timedelta(days=days)
    rows = db.scalars(select(Ticket).where(Ticket.state == "resolved", Ticket.resolved_at <= cutoff)).all()
    for t in rows:
        apply(db, t, None, {"state": "closed"}, now)
        log(db, None, f"Closed automatically {days} days after it was resolved", ticket=t)
    return len(rows)


def visible_to(t: Ticket, person: Person | None, granted: set[int]) -> bool:
    if person is not None and person.is_agent:
        return True
    if t.id in granted:
        return True
    if person is None:
        return False
    if t.requester_id == person.id or t.opened_by_id == person.id:
        return True
    return bool(person.email) and person.email.lower() in t.watchers


def done(t: Ticket) -> bool:
    return t.state in DONE_STATES
