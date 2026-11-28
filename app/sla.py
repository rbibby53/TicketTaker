"""SLA clocks: a response clock (stops at the first agent reply / work started) and a resolution clock
(stops at resolved). Both pause while the ticket is On hold and follow the ticket's priority."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import appsettings
from .bizhours import Schedule, add_seconds, schedule_from, seconds_between
from .config import get_settings
from .models import DONE_STATES, SlaDefinition, Ticket, TicketSla, utcnow

WARN_AT = 0.75


def business_schedule(db: Session) -> Schedule:
    return schedule_from(appsettings.get(db, "business_hours"), get_settings().tz)


def _sched(sla: TicketSla, biz: Schedule) -> Schedule | None:
    return biz if sla.schedule == "business" else None


def find_definition(db: Session, target: str, kind: str, priority: int) -> SlaDefinition | None:
    rows = db.scalars(select(SlaDefinition).where(SlaDefinition.active.is_(True),
                                                  SlaDefinition.target == target)).all()
    best, best_score = None, -1
    for d in rows:
        if d.kind not in ("any", kind) or d.priority not in (0, priority):
            continue
        score = (2 if d.kind == kind else 0) + (1 if d.priority == priority else 0)
        if score > best_score:
            best, best_score = d, score
    return best


def elapsed(sla: TicketSla, now: datetime, biz: Schedule) -> int:
    e = sla.elapsed_s
    if sla.stage == "running" and sla.resumed_at:
        e += seconds_between(sla.resumed_at, now, _sched(sla, biz))
    return e


def _plan(sla: TicketSla, biz: Schedule) -> None:
    """Recompute due/warn times for a running clock."""
    s = _sched(sla, biz)
    start = sla.resumed_at or sla.started_at
    sla.due_at = add_seconds(start, max(0, sla.duration_s - sla.elapsed_s), s)
    warn_left = int(sla.duration_s * WARN_AT) - sla.elapsed_s
    sla.warn_at = None if sla.warned else add_seconds(start, max(0, warn_left), s)


def _start(db: Session, ticket: Ticket, target: str, now: datetime, biz: Schedule) -> TicketSla | None:
    d = find_definition(db, target, ticket.kind, ticket.priority)
    if d is None:
        return None
    sla = TicketSla(ticket=ticket, definition_id=d.id, target=target, name=d.name, schedule=d.schedule,
                    duration_s=d.minutes * 60, stage="running", started_at=now, resumed_at=now, elapsed_s=0)
    _plan(sla, biz)
    db.add(sla)
    return sla


def _pause(sla: TicketSla, now: datetime, biz: Schedule) -> None:
    if sla.stage != "running":
        return
    sla.elapsed_s = elapsed(sla, now, biz)
    sla.stage, sla.resumed_at, sla.due_at, sla.warn_at = "paused", None, None, None


def _resume(sla: TicketSla, now: datetime, biz: Schedule) -> None:
    if sla.stage not in ("paused", "achieved"):
        return
    sla.stage, sla.resumed_at, sla.stopped_at = "running", now, None
    _plan(sla, biz)


def _stop(sla: TicketSla, now: datetime, biz: Schedule) -> None:
    if sla.stage not in ("running", "paused"):
        return
    sla.elapsed_s = elapsed(sla, now, biz)
    if sla.elapsed_s > sla.duration_s and not sla.breached:
        sla.breached = True
        sla.breached_at = now
    sla.stage, sla.resumed_at, sla.due_at, sla.warn_at, sla.stopped_at = "achieved", None, None, None, now


def sync(db: Session, ticket: Ticket, now: datetime | None = None) -> None:
    """Bring a ticket's clocks in line with its current state/priority. Call after every change."""
    now = now or utcnow()
    biz = business_schedule(db)
    by_target = {s.target: s for s in ticket.slas}

    for target in ("response", "resolution"):
        sla = by_target.get(target)
        if sla is None:
            if target == "response" and (ticket.first_response_at or ticket.state in DONE_STATES):
                continue
            if target == "resolution" and ticket.state in DONE_STATES:
                continue
            sla = _start(db, ticket, target, now, biz)
            if sla is None:
                continue

        # follow priority/kind changes (keeps the time already used)
        d = find_definition(db, target, ticket.kind, ticket.priority)
        if d is not None and d.id != sla.definition_id and sla.stage in ("running", "paused"):
            sla.definition_id, sla.name, sla.schedule = d.id, d.name, d.schedule
            if sla.stage == "running":
                sla.elapsed_s = elapsed(sla, now, biz)
                sla.resumed_at = now
            sla.duration_s = d.minutes * 60
            sla.warned = sla.elapsed_s >= int(sla.duration_s * WARN_AT)
            if sla.stage == "running":
                _plan(sla, biz)

        stop = ticket.state in DONE_STATES or (target == "response" and ticket.first_response_at is not None)
        if stop:
            _stop(sla, now, biz)
        elif ticket.state == "on_hold":
            if sla.stage == "achieved" and target == "resolution":
                _resume(sla, now, biz)  # reopened straight to on hold
            _pause(sla, now, biz)
        else:
            if sla.stage == "paused" or (sla.stage == "achieved" and target == "resolution"):
                _resume(sla, now, biz)


def tick(db: Session, now: datetime | None = None) -> list[tuple[TicketSla, str]]:
    """Mark warnings/breaches that have come due. Returns [(sla, 'warn'|'breach')] for notifications."""
    now = now or utcnow()
    events: list[tuple[TicketSla, str]] = []
    rows = db.scalars(select(TicketSla).where(TicketSla.stage == "running")).all()
    for sla in rows:
        if not sla.breached and sla.due_at and sla.due_at <= now:
            sla.breached, sla.breached_at, sla.warned = True, sla.due_at, True
            events.append((sla, "breach"))
        elif not sla.warned and sla.warn_at and sla.warn_at <= now:
            sla.warned = True
            events.append((sla, "warn"))
    return events


def view(sla: TicketSla, now: datetime, biz: Schedule) -> dict:
    """Numbers for the SLA panel."""
    used = elapsed(sla, now, biz)
    pct = min(100, int(used * 100 / sla.duration_s)) if sla.duration_s else 100
    left = sla.duration_s - used
    if sla.breached or left < 0:
        status = "breached"
    elif sla.stage == "achieved":
        status = "achieved"
    elif sla.stage == "paused":
        status = "paused"
    elif used >= sla.duration_s * WARN_AT:
        status = "at_risk"
    else:
        status = "on_track"
    return {"sla": sla, "used": used, "left": left, "pct": pct, "status": status}


def fmt_duration(seconds: int) -> str:
    neg = seconds < 0
    s = abs(int(seconds))
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        out = f"{d}d {h}h"
    elif h:
        out = f"{h}h {m}m"
    else:
        out = f"{m}m"
    return f"-{out}" if neg else out
