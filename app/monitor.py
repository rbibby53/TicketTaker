"""Rocky's nightly check: run the read-only server checks once a day and open a ticket for each real problem.

- No model involved: problems, routing and priority come from fixed rules, so the tickets are predictable.
- Anything that looks wrong is checked again a few minutes later; only problems that are still there count
  (so a container caught mid-restart doesn't become a ticket).
- One ticket per problem ("fingerprint"). While that ticket is open, later nights add a "still present" work note
  instead of a new ticket; when the problem disappears, a note says so. Closing the ticket while the problem is still
  there means "known, accepted": no new ticket until the problem goes away and comes back (or, for growing counters
  in the weekly check, the number goes up, since the value is part of the fingerprint).
- Default time 05:30 (Ryan, 2026-11-28): after GLaDOS's Sunday 03:00 Appdata Backup (stops every container), Wheatley's
  03:00 Plex update, the 03:30-03:50 auto-updates and the 04:50 Plex beta updater.
"""

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import appsettings, ops, tickets
from .config import get_settings
from .db import SessionLocal
from .models import STATES, Category, Comment, Group, MonitorIssue, Ticket, utcnow

log = logging.getLogger(__name__)
CORE_CONTAINERS = {"npmplus", "authentik-server-1", "authentik-worker-1", "authentik-postgresql-1",
                   "mariadb-official", "php-fpm", "crowdsec", "authentik-outpost"}
SERVER_CATEGORY = "Server / storage"
_running = threading.Lock()


@dataclass
class Problem:
    fp: str  # stable fingerprint, e.g. "GLaDOS:container:sonarr"
    title: str
    detail: str
    impact: int
    urgency: int
    category: str  # category name
    group: str  # assignment group name
    extra: dict = field(default_factory=dict)


# ------------------------------------------------------------------ detection (pure functions over check results)


def problems_from_health(server: str, r: dict) -> list[Problem]:
    out: list[Problem] = []
    arr = r.get("array") or {}
    if arr.get("state") and arr.get("state") != "STARTED":
        out.append(Problem(f"{server}:array", f"{server}: the array is {arr['state']}",
                           f"Unraid reports the array state as {arr['state']}.", 1, 1, SERVER_CATEGORY, "Infrastructure"))
    for d in r.get("disks", []):
        n = d.get("name")
        if d.get("status") and d.get("status") != "DISK_OK":
            out.append(Problem(f"{server}:disk:{n}:status", f"{server}: {n} is {d['status']}",
                               f"Disk {n} reports {d['status']}.", 1, 1, SERVER_CATEGORY, "Infrastructure"))
        if (d.get("errors") or 0) > 0:
            out.append(Problem(f"{server}:disk:{n}:errors", f"{server}: {n} has read/write errors",
                               f"Disk {n} has {d['errors']} read/write error(s).", 2, 1, SERVER_CATEGORY, "Infrastructure"))
        if (d.get("temp_c") or 0) >= 50:
            out.append(Problem(f"{server}:disk:{n}:hot", f"{server}: {n} is running hot",
                               f"Disk {n} is at {d['temp_c']} °C.", 2, 2, SERVER_CATEGORY, "Infrastructure"))
    for mount, s in (r.get("space") or {}).items():
        free = 100 - (s.get("used_pct") or 0)
        if free < 8:
            out.append(Problem(f"{server}:space:{mount}", f"{server}: {mount} is {s.get('used_pct')}% full",
                               f"{mount}: {s.get('free_gb')} GB free of {s.get('size_gb')} GB.", 2, 3,
                               SERVER_CATEGORY, "Infrastructure"))
    return out


def problems_from_containers(server: str, r: dict, ignore: set[str]) -> list[Problem]:
    out = []
    for c in r.get("containers", []):
        n = c.get("name", "")
        if n.lower() in ignore:
            continue
        bad = c.get("state") != "running" or (c.get("health") and c.get("health") != "healthy")
        if not bad:
            continue
        what = c.get("state") if c.get("state") != "running" else c.get("health")
        core = n.lower() in CORE_CONTAINERS
        out.append(Problem(f"{server}:container:{n}", f"{server}: container {n} is {what}",
                           f"Container {n} on {server} is {what} (restarts so far: {c.get('restarts')}, "
                           f"started {c.get('started')}).", 1 if core else 2, 1 if core else 2,
                           SERVER_CATEGORY, "Infrastructure", {"container": n}))
    return out


def problems_from_plex(server: str, r: dict) -> list[Problem]:
    if r.get("container") and r.get("container") != "running" or r.get("local_http") not in (200, None):
        return [Problem(f"{server}:plex:down", f"{server}: Plex isn't answering",
                        "; ".join(r.get("findings", [])) or "Plex did not answer locally.", 1, 1,
                        "Media / streaming", "Infrastructure")]
    if r.get("public_http") not in (200, None):
        return [Problem(f"{server}:plex:public", f"{server}: Plex works locally but not from outside",
                        "; ".join(r.get("findings", [])), 2, 2, "Media / streaming", "Infrastructure")]
    return []


def problems_from_site(label: str, server: str, r: dict) -> list[Problem]:
    out = []
    n5 = (r.get("status") or {}).get("5xx", 0)
    if n5 >= 10:
        out.append(Problem(f"site:{label}:5xx", f"{label} is returning server errors",
                           f"{n5} server error(s) (5xx) in the last 24 h.\n" + "\n".join(r.get("recent_5xx", [])[-5:])
                           + ("\nnginx: " + "\nnginx: ".join(r.get("error_log", [])[-3:]) if r.get("error_log") else ""),
                           2, 2, "Website or online service", "Web Sites", {"site": label, "server": server}))
    for line in r.get("top_4xx", []):
        # "12× 404 /path": a page real visitors keep asking for (scanner probes are already excluded)
        try:
            count, code, path = line.split(" ", 2)
            count = int(count.rstrip("×"))
        except ValueError:
            continue
        if code == "404" and count >= 5:
            out.append(Problem(f"site:{label}:404:{path}", f"{label}: {path} is missing",
                               f"{count} requests in the last 24 h for {path} got 404 (not found).", 3, 3,
                               "Website or online service", "Web Sites", {"site": label, "server": server}))
    return out


def detect(checks: set[str]) -> tuple[list[Problem], list[str]]:
    """Run the checks once. Returns (problems, check errors). A check error starts with "<server> "."""
    s_ignore = set()
    with SessionLocal() as db:
        s_ignore = {x.strip().lower() for x in (appsettings.get(db, "monitor_ignore") or "").split(",") if x.strip()}
    found: list[Problem] = []
    errors: list[str] = []
    for server in ops.targets():
        ping = ops.call(server, "ping", timeout=20)
        if not ping.get("ok"):
            found.append(Problem(f"{server}:unreachable", f"Can't reach {server} for the nightly check",
                                 f"The ops helper on {server} did not answer: {ping.get('error')}", 1, 2,
                                 SERVER_CATEGORY, "Infrastructure"))
            continue
        if "server" in checks:
            r = ops.call(server, "server-health")
            found += problems_from_health(server, r) if r.get("ok") else []
            errors += [] if r.get("ok") else [f"{server} server-health: {r.get('error')}"]
        if "containers" in checks:
            r = ops.call(server, "container-status")
            found += problems_from_containers(server, r, s_ignore) if r.get("ok") else []
            errors += [] if r.get("ok") else [f"{server} container-status: {r.get('error')}"]
            r = ops.call(server, "plex-health")
            found += problems_from_plex(server, r) if r.get("ok") else []
            errors += [] if r.get("ok") else [f"{server} plex-health: {r.get('error')}"]
    if "sites" in checks:
        for label, s in ops.sites(refresh=True).items():
            r = ops.call(s["target"], "site-errors", s["name"])
            found += problems_from_site(label, s["target"], r) if r.get("ok") else []
    return found, errors


# ------------------------------------------------------------------ tickets


def _category(db: Session, name: str) -> Category | None:
    c = db.scalar(select(Category).where(Category.name == name))
    if c is None and name == SERVER_CATEGORY:
        g = db.scalar(select(Group).where(Group.name == "Infrastructure"))
        c = Category(name=SERVER_CATEGORY, group_id=g.id if g else None, sort=90)
        db.add(c)
        db.flush()
    return c


def record(db: Session, problems: list[Problem], when: datetime, scope: str = "nightly",
           keep: list[str] | None = None) -> dict:
    """Open/update/clear tickets for one run. Only issues of the same scope (nightly | weekly) are cleared, so the
    weekly check never "clears" what the nightly one found, and the other way round. Fingerprints in `keep`
    (problems on a server that couldn't be checked this time) are left as they are."""
    from . import assistant

    bot = assistant.bot(db)
    stamp = when.strftime("%b %-d")
    run_name = f"{scope} check"
    seen = {p.fp for p in problems} | set(keep or [])
    opened, updated, cleared, accepted = [], [], [], []
    for p in problems:
        issue = db.scalar(select(MonitorIssue).where(MonitorIssue.fingerprint == p.fp))
        t = db.get(Ticket, issue.ticket_id) if issue and issue.ticket_id else None
        if t is not None and t.is_open:
            db.add(Comment(ticket_id=t.id, author_id=bot.id, internal=True,
                           body=f"Still present in the {run_name} ({stamp}): {p.detail}"))
            issue.last_seen, issue.cleared_at, issue.detail, issue.scope = when, None, p.detail, scope
            updated.append(t.number)
            continue
        if t is not None and issue.cleared_at is None:
            # closed while still present = accepted; stay quiet until it clears and comes back
            issue.last_seen, issue.detail, issue.scope = when, p.detail, scope
            accepted.append(t.number)
            continue
        cat = _category(db, p.category)
        grp = db.scalar(select(Group).where(Group.name == p.group))
        t = tickets.create(db, kind="incident", title=p.title[:200],
                           description=f"{p.detail}\n\n*Opened automatically by {bot.label}'s {run_name}. "
                                       f"Close this ticket once it's fixed (or if you accept it as it is). A new ticket opens only if the problem goes away and comes back.*",
                           requester=bot, opened_by=bot, source="monitor", impact=p.impact, urgency=p.urgency,
                           category=cat, group=grp)
        if issue is None:
            issue = MonitorIssue(fingerprint=p.fp, first_seen=when)
            db.add(issue)
        issue.ticket_id, issue.last_seen, issue.cleared_at, issue.detail, issue.scope = t.id, when, None, p.detail, scope
        opened.append(t.number)
    for issue in db.scalars(select(MonitorIssue).where(MonitorIssue.cleared_at.is_(None),
                                                       MonitorIssue.scope == scope)).all():
        if issue.fingerprint in seen:
            continue
        t = db.get(Ticket, issue.ticket_id) if issue.ticket_id else None
        issue.cleared_at = when
        if t is not None and t.is_open:
            db.add(Comment(ticket_id=t.id, author_id=bot.id, internal=True,
                           body=f"No longer detected in the {run_name} ({stamp}). Close this ticket if it's fixed."))
            cleared.append(t.number)
    db.commit()
    return {"opened": opened, "updated": updated, "cleared": cleared, "accepted": accepted}


def items_for(db: Session, problems: list[Problem], res: dict) -> list[str]:
    """One line per problem: its ticket and what happened to it this run (admin page and weekly email)."""
    out = []
    for p in problems:
        i = db.scalar(select(MonitorIssue).where(MonitorIssue.fingerprint == p.fp))
        t = db.get(Ticket, i.ticket_id) if i and i.ticket_id else None
        if t is None:
            out.append(p.title)
            continue
        how = ("new ticket" if t.number in res.get("opened", []) else
               f"ticket {STATES.get(t.state, t.state).lower()} while it was still there, so treated as accepted"
               if t.number in res.get("accepted", []) else "ticket still open")
        out.append(f"{t.number} · {p.title} ({how})")
    return out


# ------------------------------------------------------------------ running


def checks_enabled(db: Session) -> set[str]:
    c = appsettings.get(db, "monitor_checks")
    return set(c) if isinstance(c, list) else {"server", "containers", "sites"}


def run(confirm_after: int = 300, by: str = "schedule") -> dict | None:
    """One nightly pass (blocking; call in a thread). Returns the summary, or None if a run is already going."""
    if not _running.acquire(blocking=False):
        return None
    try:
        with SessionLocal() as db:
            checks = checks_enabled(db)
        first, errors = detect(checks)
        problems = first
        if first and confirm_after:
            time.sleep(confirm_after)
            again, errors = detect(checks)
            still = {p.fp for p in again}
            problems = [p for p in again if p.fp in {q.fp for q in first} and p.fp in still]
        now = utcnow()
        with SessionLocal() as db:
            down = {e.split(" ", 1)[0] for e in errors} | {p.fp.split(":", 1)[0] for p in problems if p.fp.endswith(":unreachable")}
            keep = [i.fingerprint for i in db.scalars(select(MonitorIssue).where(
                MonitorIssue.scope == "nightly", MonitorIssue.cleared_at.is_(None))).all()
                if i.fingerprint.split(":", 1)[0] in down]
            res = record(db, problems, now, keep=keep)
            summary = {"at": now.isoformat(timespec="seconds"), "by": by, "problems": [p.title for p in problems],
                       "items": items_for(db, problems, res), "transient": len(first) - len(problems),
                       "errors": errors, **res}
            appsettings.put(db, "monitor_last", summary)
            appsettings.put(db, "monitor_last_date", datetime.now(get_settings().tz).date().isoformat())
            db.commit()
        log.info("Nightly check: %s", json.dumps(summary))
        from . import diagnose

        diagnose.start(res["opened"], problems)
        return summary
    finally:
        _running.release()


def due(db: Session, now_local: datetime | None = None) -> bool:
    if not ops.enabled() or not appsettings.get(db, "monitor_enabled"):
        return False
    now_local = now_local or datetime.now(get_settings().tz)
    hh, mm = (int(x) for x in str(appsettings.get(db, "monitor_time") or "05:30").split(":"))
    if (now_local.hour, now_local.minute) < (hh, mm):
        return False
    # once a day, and only within 3 hours of the set time (no surprise run when the app restarts at noon)
    if appsettings.get(db, "monitor_last_date") == now_local.date().isoformat():
        return False
    return (now_local.hour * 60 + now_local.minute) - (hh * 60 + mm) < 180


def tick() -> None:
    """Called from the housekeeping loop every 30 s."""
    with SessionLocal() as db:
        go = due(db)
        if go:  # mark now so the next tick doesn't start a second run while this one waits to confirm
            appsettings.put(db, "monitor_last_date", datetime.now(get_settings().tz).date().isoformat())
            db.commit()
    if go:
        threading.Thread(target=run, name="nightly-check", daemon=True).start()
