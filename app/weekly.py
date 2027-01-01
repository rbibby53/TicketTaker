"""Rocky's weekly deep check (Ryan, 2026-11-28: "a weekly check that dives deep and checks everything it possibly can").

Areas (his picks): disks & backups, logs & recurring errors, updates & security, media & downloads.
Default Sunday 06:30 local time, after the 03:00 Sunday Appdata Backup and the nightly check at 05:30.

- Fixed rules, no model: the same facts give the same tickets and the same report.
- Tickets only for real problems, one per problem (same fingerprint/dedup as the nightly check, scope "weekly", so the
  two checks never clear each other's issues). Counters that only ever grow (reallocated sectors, CRC errors) carry
  their value in the fingerprint: a closed ticket is reopened only if the number goes up again.
- Everything else (updates waiting, download queues, the noisiest logs) goes in the report only. The report is
  emailed to every admin and kept on the admin page (Administration → AI).
"""

import json
import logging
import re
import threading
from datetime import datetime

from sqlalchemy import select

from . import appsettings, mail, monitor, ops, tickets
from .config import get_settings
from .db import SessionLocal
from .models import MonitorIssue, Ticket, utcnow
from .monitor import SERVER_CATEGORY, Problem

log = logging.getLogger(__name__)
_running = threading.Lock()
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

# backups that must be fresh: name as tt-ops.php reports it → max age in days. Plex/Authentik dumps are taken only
# before an update, so their age says nothing on its own and they're report-only.
BACKUP_MAX_DAYS = {"Appdata Backup": 8, "TicketTaker database": 2}
LOG_TICKET_MIN = 1000  # one error shape seen this often in a week is worth a look
PARITY_MAX_DAYS = 40


def _p(server: str, key: str, title: str, detail: str, impact: int, urgency: int,
       category: str = SERVER_CATEGORY, group: str = "Infrastructure") -> Problem:
    return Problem(f"{server}:weekly:{key}", f"{server}: {title}", detail, impact, urgency, category, group)


def problems_from_deep(server: str, r: dict) -> list[Problem]:
    out: list[Problem] = []
    for d in r.get("smart") or []:
        n, a = d.get("name") or d.get("device") or "?", d.get("attributes") or {}
        if d.get("passed") is False:
            out.append(_p(server, f"smart:{n}:failed", f"{n} fails its SMART health check",
                          f"SMART overall health for {n} ({d.get('device')}) is FAILED. Plan a replacement now.", 1, 2))
        for k, label in (("reallocated", "reallocated sectors"), ("pending", "pending sectors"),
                         ("offline_uncorrectable", "uncorrectable sectors")):
            v = a.get(k) or 0
            if v > 0:
                out.append(_p(server, f"smart:{n}:{k}:{v}", f"{n} has {v} {label}",
                              f"SMART on {n}: {v} {label}. Watch whether the number keeps growing.", 2, 2))
        if (a.get("media_errors") or 0) > 0:
            out.append(_p(server, f"smart:{n}:media:{a['media_errors']}", f"{n} has {a['media_errors']} NVMe media errors",
                          f"NVMe SMART on {n}: {a['media_errors']} media and data integrity error(s).", 2, 2))
        if a.get("critical_warning"):
            out.append(_p(server, f"smart:{n}:critical:{a['critical_warning']}", f"{n} raises an NVMe critical warning",
                          f"NVMe SMART on {n}: critical warning flags = {a['critical_warning']}.", 1, 2))
        if (a.get("wear_pct") or 0) >= 90:
            out.append(_p(server, f"smart:{n}:wear:{a['wear_pct'] // 5 * 5}", f"{n} is {a['wear_pct']}% worn",
                          f"NVMe {n} has used {a['wear_pct']}% of its rated write endurance. Plan a replacement.", 3, 3))
        if a.get("spare_pct") is not None and a["spare_pct"] < 20:
            out.append(_p(server, f"smart:{n}:spare", f"{n} is running out of spare blocks",
                          f"NVMe {n}: {a['spare_pct']}% spare capacity left.", 2, 2))
        if (a.get("crc") or 0) > 0:
            out.append(_p(server, f"smart:{n}:crc:{a['crc']}", f"{n} has {a['crc']} cable (CRC) errors",
                          f"SMART on {n}: {a['crc']} UDMA CRC errors, usually a loose or bad SATA cable.", 3, 3))
    par = r.get("parity") or {}
    if par.get("errors"):
        out.append(_p(server, f"parity:errors:{par.get('last')}", f"last parity check found {par['errors']} errors",
                      f"Parity check of {par.get('last')} ({par.get('hours')} h) ended with {par['errors']} error(s).", 2, 2))
    if (par.get("days_ago") or 0) > PARITY_MAX_DAYS:
        out.append(_p(server, "parity:old", "no parity check for over 40 days",
                      f"Last parity check: {par.get('last')} ({days(par.get('days_ago'))} ago).", 3, 3))
    ages = r.get("backups_days_ago") or {}
    for name, limit in BACKUP_MAX_DAYS.items():
        if name not in ages:  # this server doesn't have that backup at all
            continue
        age = ages[name]  # None = folder exists but no backup in it
        if age is None or age > limit:
            when = "none found" if age is None else f"newest is {age} days old"
            out.append(_p(server, f"backup:{name}", f"{name} backups are stale",
                          f"{name}: {when} (expected at most {limit} days).", 2, 2))
    sec = r.get("security_scan") or {}
    if sec.get("new_criticals"):
        out.append(_p(server, f"security:{sec.get('date')}", f"{sec['new_criticals']} new critical vulnerabilities",
                      f"The weekly security scan of {sec.get('date')} found {sec['new_criticals']} new critical CVE(s).\n"
                      + (sec.get("summary") or ""), 2, 2))
    elif sec and (sec.get("days_ago") or 0) > 9:
        out.append(_p(server, "security:stale", "the weekly security scan hasn't run",
                      f"Last security scan: {sec.get('date')} ({sec.get('days_ago')} days ago).", 3, 3))
    for c in r.get("certificates") or []:
        if (c.get("days_left") if c.get("days_left") is not None else 99) < 2:
            out.append(_p(server, f"cert:{c.get('cert')}", f"certificate {c.get('cert')} is about to expire",
                          f"{c.get('cert')} ({', '.join(c.get('hosts', [])[:5])}) has {c.get('days_left')} day(s) left "
                          f"and hasn't renewed (they are 6-day certificates that renew daily).", 2, 1,
                          "Website or online service", "Web Sites"))
    cs = r.get("crowdsec")
    if cs:
        for b in cs.get("bouncers") or []:
            if (b.get("minutes_since_pull") or 0) > 60:
                out.append(_p(server, f"crowdsec:bouncer:{b.get('name')}", f"CrowdSec bouncer {b.get('name')} isn't updating",
                              f"Bouncer {b.get('name')} last pulled decisions {b.get('minutes_since_pull')} minutes ago.", 2, 2))
        if cs.get("capi") is False:
            out.append(_p(server, "crowdsec:capi", "CrowdSec community blocklist is off",
                          "cscli capi status doesn't report the central API as enabled.", 3, 3))
    for app, items in (r.get("arr_health") or {}).items():
        for it in items or []:
            if it.get("type") == "error":
                msg = it.get("message", "")
                out.append(_p(server, f"arr:{app}:{msg[:80]}", f"{app.capitalize()} reports a problem",
                              f"{app.capitalize()} health check: {msg}", 3, 3, "Media / streaming"))
    for lib in r.get("plex_libraries") or []:
        if (lib.get("days_since_scan") or 0) > 7 and not lib.get("refreshing"):
            out.append(_p(server, f"plex:scan:{lib.get('title')}", f"Plex library {lib.get('title')} isn't scanning",
                          f"Plex last scanned {lib.get('title')} {lib.get('days_since_scan')} days ago.", 3, 3, "Media / streaming"))
    for cname, g in (r.get("logs") or {}).items():
        for top in _meaningful(g)[:1]:
            if (top.get("n") or 0) >= LOG_TICKET_MIN:
                out.append(_p(server, f"log:{cname}:{top.get('id') or top.get('example', '')[:60]}",
                              f"{cname} keeps logging the same error",
                              f"{top['n']} times in 7 days, for example:\n{top.get('example', '')}", 3, 3))
    return out


# log lines that say nothing on their own: stack-trace fragments, JSON log records at info/debug/warning level, logrotate
_NOISE = re.compile(r'^-+ ?end of inner exception|^\s*at [\w.<>]|^"severity"|"level":\s*"(info|debug|trace|warning)"'
                    r'|^renaming /|^traceback \(most recent call last\):?$|^[\s\]\}\),]*$', re.I)


def _meaningful(g: dict) -> list[dict]:
    """The container's most frequent error shapes, without the noise above."""
    return [t for t in (g.get("top") or []) if not _NOISE.search(t.get("example", ""))]


def plural(n, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def days(x) -> str:
    return plural(x if x is not None else "?", "day")


def report_sections(server: str, r: dict, dl: dict | None) -> list[tuple[str, list[str]]]:
    """What the email and the admin page show for one server (plain sentences, no client IPs)."""
    disks, logs, upd, media = [], [], [], []
    smart = r.get("smart") or []
    bad = [d for d in smart if d.get("passed") is False]
    disks.append(f"SMART health: all {len(smart)} drives pass." if not bad else
                 f"SMART health: {len(smart) - len(bad)} of {len(smart)} drives pass; failing: {', '.join(d.get('name', '?') for d in bad)}.")
    labels = {"reallocated": "reallocated sectors", "pending": "pending sectors", "offline_uncorrectable": "uncorrectable sectors",
              "crc": "cable (CRC) errors", "media_errors": "media errors"}
    for d in smart:
        a = d.get("attributes") or {}
        worn = a.get("wear_pct")
        bits = [f"{a[k]} {v}" for k, v in labels.items() if a.get(k)]
        if bits or worn:
            disks.append(f"{d.get('name')}: " + ", ".join(bits + ([f"{worn}% of its rated writes used"] if worn else [])) + ".")
    par = r.get("parity") or {}
    if par:
        disks.append(f"Last parity check: {par.get('last')} ({days(par.get('days_ago'))} ago), took {par.get('hours')} h, "
                     f"{plural(par.get('errors') or 0, 'error')}.")
    for name, age in (r.get("backups_days_ago") or {}).items():
        disks.append(f"{name}: " + ("none found." if age is None else f"newest is {days(age)} old."))
    for cname, g in (r.get("logs") or {}).items():
        top = (_meaningful(g) or [None])[0]
        if top and len(logs) < 5:
            logs.append(f"{cname}: {top.get('n')}× in 7 days: {top.get('example', '')[:160]}")
    if not logs:
        logs.append("No recurring errors in the last 7 days.")
    u = r.get("updates") or {}
    plugins = u.get("plugins") or []
    upd.append(f"Unraid {u.get('unraid') or '?'}. " + (f"Plugin updates waiting: {', '.join(plugins)}." if plugins else
               f"No plugin updates waiting (last checked {u.get('plugins_checked') or 'never'})."))
    sec = r.get("security_scan")
    if sec:
        upd.append(f"Security scan of {sec.get('date')}: " + (plural(sec["new_criticals"], "new critical vulnerability", "new critical vulnerabilities")
                   if sec.get("new_criticals") else "no new critical vulnerabilities") + ".")
    certs = r.get("certificates") or []
    if certs:
        low = min(certs, key=lambda c: c.get("days_left") if c.get("days_left") is not None else 99)
        upd.append(f"{plural(len(certs), 'certificate')} in use; the next to expire is {low.get('cert')} in "
                   f"{days(low.get('days_left'))} (they're 6-day certificates, renewed daily).")
    cs = r.get("crowdsec")
    if cs:
        upd.append("CrowdSec: " + ", ".join(f"bouncer {b.get('name')} pulled {b.get('minutes_since_pull')} min ago" for b in cs.get("bouncers") or [])
                   + f"; community blocklist {'on' if cs.get('capi') else 'OFF'}.")
    for app, items in (r.get("arr_health") or {}).items():
        media.append(f"{app.capitalize()}: " + ("; ".join(f"{i.get('type')}: {i.get('message')}" for i in items) or "healthy"))
    libs = r.get("plex_libraries") or []
    if libs:
        oldest = max(libs, key=lambda x: x.get("days_since_scan") or 0)
        media.append(f"Plex: {plural(len(libs), 'library', 'libraries')}, all scanned within "
                     f"{days(oldest.get('days_since_scan'))} (oldest: {oldest.get('title')}).")
    if dl and dl.get("ok"):
        media += [x[:1].upper() + x[1:] for x in dl.get("findings") or []] or ["Download queues: nothing needs attention."]
    elif dl:
        media.append(f"Download queues: couldn't check ({dl.get('error')}).")
    return [("Disks & backups", disks), ("Logs & recurring errors", logs), ("Updates & security", upd),
            ("Media & downloads", media)]


def run(by: str = "schedule") -> dict | None:
    """One weekly pass (blocking; call in a thread). Returns the summary, or None if a run is already going."""
    if not _running.acquire(blocking=False):
        return None
    try:
        problems: list[Problem] = []
        report: list[dict] = []
        errors: list[str] = []
        for server in ops.targets():
            r = ops.call(server, "deep-check")
            if not r.get("ok"):
                errors.append(f"{server}: {r.get('error')}")
                report.append({"server": server, "error": r.get("error"), "sections": []})
                continue
            dl = ops.call(server, "downloads")
            problems += problems_from_deep(server, r)
            report.append({"server": server, "sections": [{"title": t, "lines": ls} for t, ls in report_sections(server, r, dl)]})
        now = utcnow()
        with SessionLocal() as db:
            # a server we couldn't read must not "clear" its open weekly issues
            if errors:
                failed = {e.split(":", 1)[0] for e in errors}
                keep = [i.fingerprint for i in db.scalars(select(MonitorIssue).where(
                    MonitorIssue.scope == "weekly", MonitorIssue.cleared_at.is_(None))).all()
                    if i.fingerprint.split(":", 1)[0] in failed]
            else:
                keep = []
            res = monitor.record(db, problems, now, scope="weekly", keep=keep)
            summary = {"at": now.isoformat(timespec="seconds"), "by": by, "problems": [p.title for p in problems],
                       "items": monitor.items_for(db, problems, res), "errors": errors, "report": report, **res}
            summary["cleared_items"] = [f"{num} · {title}" for num, title in
                                        db.execute(select(Ticket.number, Ticket.title).where(Ticket.number.in_(res["cleared"])))]
            from . import diagnose

            brief = diagnose.weekly_brief(db, summary)
            if brief:
                summary["brief"] = brief
            appsettings.put(db, "weekly_last", summary)
            appsettings.put(db, "weekly_last_date", datetime.now(get_settings().tz).date().isoformat())
            _email(db, summary)
            db.commit()
        log.info("Weekly check: %s", json.dumps({k: v for k, v in summary.items() if k != "report"}))
        diagnose.start(res["opened"], problems)
        return summary
    finally:
        _running.release()


def split_items(summary: dict) -> tuple[list[str], list[str]]:
    """(needs attention, accepted earlier): accepted = its ticket was closed while the problem was still there."""
    acc = tuple(f"{n} " for n in summary.get("accepted") or [])
    items = summary.get("items") or summary.get("problems") or []
    todo = [i for i in items if not (acc and i.startswith(acc))]
    accepted = [re.sub(r" \(ticket [^()]*accepted\)$", "", i) for i in items if acc and i.startswith(acc)]
    return todo, accepted


def email_parts(summary: dict) -> tuple[str, list[str], list[tuple[str, list[str]]]]:
    """Subject, opening lines and sections of the weekly email (also used by tests)."""
    todo, accepted = split_items(summary)
    servers = [s["server"] for s in summary["report"]]
    where = " and ".join(servers) if len(servers) <= 2 else ", ".join(servers)
    if todo:
        subject = f"Weekly check: {plural(len(todo), 'problem')} to look at"
        lines = [f"{plural(len(todo), 'problem')} on {where} to look at."]
        if summary.get("opened"):
            lines.append(f"{plural(len(summary['opened']), 'new ticket was', 'new tickets were')} opened.")
    else:
        subject = "Weekly check: all clear" if not accepted else "Weekly check: nothing new"
        lines = [f"Nothing new to look at on {where}."]
    if accepted:
        lines.append(f"{plural(len(accepted), 'known problem is', 'known problems are')} still there but accepted "
                     "(the ticket was closed while it was present).")
    sections: list[tuple[str, list[str]]] = []
    brief = summary.get("brief")
    if brief:
        lines.append(brief["headline"])
        if brief.get("points"):
            sections.append((f"What matters this week (written by {brief.get('model') or 'Claude'}; check it against the report)", brief["points"]))
    if todo:
        sections.append(("To look at", todo))
    if summary.get("cleared_items"):
        sections.append(("No longer detected (close these tickets if they're fixed)", summary["cleared_items"]))
    if summary.get("errors"):
        sections.append(("Couldn't check", summary["errors"]))
    if accepted:
        sections.append(("Still there, accepted", accepted))
    for srv in summary["report"]:
        for sec in srv["sections"]:
            sections.append((f"{srv['server']}: {sec['title']}", sec["lines"]))
    return subject, lines, sections


def _email(db, summary: dict) -> None:
    s = get_settings()
    subject, lines, sections = email_parts(summary)
    for a in tickets.admins(db):
        if a.is_bot:
            continue
        if a.email and mail.valid_email(a.email):
            mail.queue(db, a.email, subject, heading="Weekly server check", lines=lines, sections=sections,
                       button_url=f"{s.base_url}/admin/checks#weekly-report", button_label="Open the full report",
                       footer=f"Sent by {s.app_name}'s weekly server check to every admin. Change the day and time, or turn it "
                              "off, under Admin → Server checks.")


def due(db, now_local: datetime | None = None) -> bool:
    if not ops.enabled() or not appsettings.get(db, "weekly_enabled"):
        return False
    now_local = now_local or datetime.now(get_settings().tz)
    day = appsettings.get(db, "weekly_day")
    if now_local.weekday() != (6 if day is None else int(day)):
        return False
    hh, mm = (int(x) for x in str(appsettings.get(db, "weekly_time") or "06:30").split(":"))
    if (now_local.hour, now_local.minute) < (hh, mm):
        return False
    if appsettings.get(db, "weekly_last_date") == now_local.date().isoformat():
        return False
    return (now_local.hour * 60 + now_local.minute) - (hh * 60 + mm) < 180


def tick() -> None:
    with SessionLocal() as db:
        go = due(db)
        if go:
            appsettings.put(db, "weekly_last_date", datetime.now(get_settings().tz).date().isoformat())
            db.commit()
    if go:
        threading.Thread(target=run, name="weekly-check", daemon=True).start()
