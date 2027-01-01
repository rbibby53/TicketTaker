"""Ask Rocky: an admin console where you ask the assistant to check on or do things in plain language.

The model only *chooses* one action from a fixed list and fills in validated arguments. Read-only checks run at
once and the model explains the results; anything that changes a server comes back as a proposal that runs only
after the admin presses Confirm. Every change also goes to the server change log (see ops.log_change).
"""

import json
import logging
import re

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import kb, ops, triage
from .models import OpsRun, Person, RockyMessage, Ticket

log = logging.getLogger(__name__)

READ = ["plex-health", "server-health", "downloads", "container-status", "site-errors", "kb-search", "ticket-search"]
CHANGE = ["plex-restart", "plex-update", "container-restart", "site-edit"]
ACTIONS = ["answer"] + READ + CHANGE
LABEL = {"plex-health": "Plex check", "server-health": "Server health", "downloads": "Download queues",
         "container-status": "Containers", "site-errors": "Website errors", "kb-search": "Knowledge base",
         "ticket-search": "Tickets", "plex-restart": "Restart Plex", "plex-update": "Update Plex",
         "container-restart": "Restart a container", "site-edit": "Site text change"}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
ANSI = re.compile(r"\x1b?\[[0-9;]*m")  # terminal colours in container logs


def say(db: Session, me: Person, text: str, kind: str = "text", data: dict | None = None,
        status: str = "") -> RockyMessage:
    m = RockyMessage(person_id=me.id, role="rocky", kind=kind, text=text[:6000], data_json=json.dumps(data or {}),
                     status=status)
    db.add(m)
    db.commit()
    return m


def history(db: Session, me: Person, limit: int = 40) -> list[RockyMessage]:
    rows = db.scalars(select(RockyMessage).where(RockyMessage.person_id == me.id, RockyMessage.hidden.is_(False))
                      .order_by(RockyMessage.id.desc()).limit(limit)).all()
    return list(reversed(rows))


# ------------------------------------------------------------------ planning


def _context(db: Session) -> str:
    from . import assistant

    sites = ops.sites()
    lines = [f"Servers: {', '.join(ops.targets())} (GLaDOS is the main server; Wheatley is at the lake house)."]
    if sites:
        lines.append("Hosted websites: " + "; ".join(f"{k} ({v['target']}{': ' + v.get('description', '') if v.get('description') else ''})"
                                                  for k, v in sites.items()))
    for t in ops.targets():
        r = ops.call(t, "container-status", timeout=20)
        if r.get("ok"):
            names = [c["name"] for c in r.get("containers", [])]
            rs = [c["name"] for c in r.get("containers", []) if c.get("restartable")]
            lines.append(f"Containers on {t}: {', '.join(names)}. Restartable: {', '.join(rs) or 'none'}.")
    return "\n".join(lines)


def plan(db: Session, me: Person, question: str) -> dict:
    from . import assistant

    name = assistant.name(db)
    convo = "\n".join(f"{'Admin' if m.role == 'user' else name}: {m.text[:400]}" for m in history(db, me, 8))
    targets = list(ops.targets()) or ["none"]
    sites = list(ops.sites()) + ["none"]
    out = triage.ask_json(
        f"You are {name}, the assistant for a family's home servers and help desk. The admin asks you to check on "
        "or do something. Choose exactly ONE action:\n"
        "- answer: a plain answer, or a question back if it's unclear (no server action)\n"
        "- plex-health: check Plex (status, versions, who is watching, recent errors)\n"
        "- server-health: disks, array, temperatures, free space, load\n"
        "- downloads: SABnzbd, qBittorrent, Sonarr/Radarr/Lidarr queues (stuck or failed items)\n"
        "- container-status: one container's state and recent log problems (set container), or all containers\n"
        "- site-errors: a website's errors in the last 24 hours (set site)\n"
        "- kb-search / ticket-search: look things up in the knowledge base or past tickets (set query)\n"
        "- plex-restart / plex-update: restart or update Plex (the admin will confirm)\n"
        "- container-restart: restart one container from the restartable list (set container; admin confirms)\n"
        "- site-edit: change text on a website (set site, find = exact text now on the site, replace = new text)\n"
        "Pick the server the admin means; 'both' only for checks. Fill container (exact name from the lists), site "
        "(\"none\" if not about a website), find/replace (site-edit only) and query (searches only); leave the others "
        "empty. Never invent container or site names. 'reply' is one short sentence saying what you are doing (or "
        "your answer, for 'answer').\n"
        "Reply with JSON.",
        f"{_context(db)}\n\nConversation so far:\n{convo or '(none)'}\n\nAdmin: {question}",
        {"type": "object", "properties": {
            "action": {"type": "string", "enum": ACTIONS},
            "server": {"type": "string", "enum": targets + ["both"]},
            "container": {"type": "string", "maxLength": 64},
            "site": {"type": "string", "enum": sites},
            "find": {"type": "string", "maxLength": 300},
            "replace": {"type": "string", "maxLength": 600},
            "query": {"type": "string", "maxLength": 200},
            "reply": {"type": "string", "maxLength": 600}},
         "required": ["action", "server", "container", "site", "find", "replace", "query", "reply"]})
    return out


# ------------------------------------------------------------------ doing


def handle(db: Session, me: Person, question: str) -> None:
    """One admin message → one assistant turn (sync; read-only checks take seconds)."""
    db.add(RockyMessage(person_id=me.id, role="user", text=question[:2000]))
    db.commit()
    busy = triage.waiting_reason()
    if busy:
        say(db, me, f"{busy} I'm staying off the GPU until it's done. The quick checks above still work without me.")
        return
    try:
        p = plan(db, me, question)
    except triage.Busy as e:
        say(db, me, f"{e} I'm staying off the GPU until it's done. The quick checks above still work without me.")
        return
    except triage.TriageError as e:
        say(db, me, f"I couldn't think that through: {e}")
        return
    act = p.get("action") if p.get("action") in ACTIONS else "answer"
    reply = " ".join(str(p.get("reply") or "").split())[:600]
    if act == "answer":
        say(db, me, reply or "Could you say a bit more?")
        return
    server = p.get("server") if p.get("server") in list(ops.targets()) + ["both"] else ""
    if act in READ:
        run_checks(db, me, act, server, p, intro=reply)
    else:
        propose(db, me, act, server, p, intro=reply)


def run_checks(db: Session, me: Person, act: str, server: str, p: dict, intro: str = "", explain: bool = True) -> None:
    results: dict[str, dict] = {}
    if act == "kb-search":
        rows = kb.search(db, str(p.get("query") or ""), Person(is_agent=True), limit=5)
        results["knowledge base"] = {"ok": True, "findings": [f"{a.number}: {a.title}" for a in rows] or ["No matching articles."],
                                     "links": [{"title": f"{a.number} {a.title}", "url": f"/kb/{a.number}"} for a in rows]}
    elif act == "ticket-search":
        q = str(p.get("query") or "")
        ws = kb.words(q)[:6]
        stmt = select(Ticket)
        if ws:
            stmt = stmt.where(or_(*[Ticket.title.ilike(f"%{w}%") for w in ws], *[Ticket.description.ilike(f"%{w}%") for w in ws]))
        rows = db.scalars(stmt.order_by(Ticket.id.desc()).limit(8)).all()
        results["tickets"] = {"ok": True, "findings": [f"{t.number} ({t.state.replace('_', ' ')}): {t.title}"
                                                      + (f" Resolution: {t.resolution_notes[:120]}" if t.resolution_notes else "")
                                                      for t in rows] or ["No matching tickets."],
                              "links": [{"title": f"{t.number} {t.title}", "url": f"/tickets/{t.number}"} for t in rows]}
    elif act == "site-errors":
        s = ops.sites().get(str(p.get("site") or ""))
        if not s:
            say(db, me, "Which website? I couldn't match it to one of the hosted sites.")
            return
        results[p["site"]] = ops.call(s["target"], "site-errors", s["name"])
    else:
        args = []
        want = str(p.get("container") or "") if act == "container-status" else ""
        if want and not NAME_RE.match(want):
            say(db, me, "That doesn't look like a container name.")
            return
        for t in (list(ops.targets()) if server in ("both", "") else [server]):
            if want:
                real = resolve_container(t, want)
                if real is None:
                    if server in ("both", ""):
                        continue  # it only exists on the other server
                    results[t] = {"ok": False, "error": f"No container called '{want}' on {t}."}
                    continue
                results[t] = ops.call(t, act, real)
            else:
                results[t] = ops.call(t, act)
        if want and not results:
            say(db, me, f"I couldn't find a container called '{want}' on any server.")
            return
    data = {"action": act, "results": results}
    text = intro
    if explain:
        try:
            text = explain_results(db, me, act, results) or intro
        except triage.TriageError:
            text = intro or "Here's what I found:"
    say(db, me, text or "Here's what I found:", kind="result", data=data)


def explain_results(db: Session, me: Person, act: str, results: dict) -> str:
    from . import assistant

    # A small model mixes things up when handed raw disk lists from two servers, so it gets a short, per-server
    # digest of the facts that matter (the full data stays in "Details" on the page).
    blob = "\n\n".join(f"<server name=\"{k}\">\n{digest(act, r)}\n</server>" for k, r in results.items()
                       if isinstance(r, dict))[:5000]
    out = triage.ask_json(
        f"You are {assistant.name(db)}. Explain these check results to the admin in 2-5 short sentences: what's fine "
        "and what needs attention, with the concrete numbers or names. Use only facts stated below and keep each "
        "server's facts with that server; never move a number from one server to another. Spun-down disks are "
        "normal. Many log warnings are routine noise; say so when that's the case. Reply with JSON: text.",
        f"Check: {LABEL.get(act, act)}\n{blob}",
        {"type": "object", "properties": {"text": {"type": "string", "maxLength": 900}}, "required": ["text"]})
    return " ".join(str(out.get("text") or "").split())[:900]


def digest(act: str, r: dict) -> str:
    """Plain-text facts for one server's result."""
    if not r.get("ok", True):
        return f"Check failed: {r.get('error')}"
    findings = r.get("findings", [])
    if act == "downloads":  # the per-app lines below already carry the counts; keep only what they don't say
        findings = [f for f in findings if any(k in f for k in ("did not answer", "paused", "connection", "look normal"))]
    lines = [f"- {f}" for f in findings]
    if act == "server-health":
        for m, s in (r.get("space") or {}).items():
            lines.append(f"- {m}: {s.get('used_pct')}% used, {s.get('free_gb')} GB free of {s.get('size_gb')} GB")
        for d in r.get("disks", []):
            if d.get("status") != "DISK_OK" or (d.get("temp_c") or 0) >= 50 or d.get("errors"):
                lines.append(f"- disk {d.get('name')}: {d.get('status')}, {d.get('temp_c')} °C, {d.get('errors')} errors")
        if r.get("memory_gb"):
            lines.append(f"- memory: {r['memory_gb'].get('available')} GB free of {r['memory_gb'].get('total')} GB; "
                         f"load {', '.join(str(x) for x in r.get('load', []))}; up {r.get('uptime_days')} days")
    elif act == "downloads":
        sab = r.get("sabnzbd") or {}
        if sab:
            lines.append(f"- SABnzbd: {sab.get('status')}, {sab.get('items')} in queue"
                         + (f"; recent failures: {'; '.join(sab.get('recent_failures', [])[:3])}" if sab.get("recent_failures") else ""))
        q = r.get("qbittorrent") or {}
        if q:
            lines.append(f"- qBittorrent: {q.get('active')} active, {q.get('stalled')} stalled, {q.get('errored')} errored, "
                         f"{q.get('download_speed_kb')} KB/s, {q.get('connection')}")
        for app in ("sonarr", "radarr", "lidarr"):
            a = r.get(app) or {}
            if a:
                lines.append(f"- {app}: {a.get('queue')} in queue, {a.get('needs_attention')} need attention"
                             + (f": {'; '.join(a.get('stuck', [])[:4])}" if a.get("stuck") else ""))
    elif act == "container-status":
        c = r.get("container")
        if c:
            lines.append(f"- {c.get('name')}: {c.get('state')} {c.get('health') or ''}, {c.get('restarts')} restarts, "
                         f"{r.get('log_issue_count')} warning/error log lines in the {r.get('window')}")
            lines += [f"  log: {ANSI.sub('', l)[:200]}" for l in r.get("log_issues", [])[-4:]]
        elif r.get("containers") is not None:
            lines.append(f"- {len(r['containers'])} containers; problems: {', '.join(r.get('problems', [])) or 'none'}")
    elif act == "plex-health":
        lines.append(f"- version {r.get('installed')}, newest beta {r.get('newest_beta')}, "
                     f"{(r.get('busy') or {}).get('sessions')} playing")
    elif act == "site-errors":
        lines.append(f"- status counts {r.get('status')}; blocked scanner probes {r.get('blocked_probes')}")
        lines += [f"- client error: {x}" for x in r.get("top_4xx", [])[:5]]
        lines += [f"- server error: {x}" for x in r.get("recent_5xx", [])[-3:]]
    return "\n".join(lines) or "- (no details)"


def propose(db: Session, me: Person, act: str, server: str, p: dict, intro: str = "") -> None:
    targets = list(ops.targets())
    if act in ("plex-restart", "plex-update", "container-restart") and server not in targets:
        say(db, me, f"Which server: {' or '.join(targets)}?")
        return
    data: dict = {"action": act, "server": server}
    if act == "plex-restart":
        text = (f"Restart the Plex server on {server}? It refuses if anyone is watching and keeps the same version.")
    elif act == "plex-update":
        text = (f"Run the Plex beta updater on {server} now? It waits for nobody to be watching, snapshots the "
                "database and rolls back on failure.")
    elif act == "container-restart":
        st = ops.call(server, "container-status")
        allowed = {x["name"] for x in st.get("containers", []) if x.get("restartable")} if st.get("ok") else set()
        c = next((n for n in allowed if n.lower() == str(p.get("container") or "").lower()), str(p.get("container") or ""))
        if c not in allowed:
            say(db, me, f"I can't restart '{c}' on {server}. Restartable there: {', '.join(sorted(allowed)) or 'none'}.")
            return
        data["container"] = c
        text = f"Restart `{c}` on {server}? It refuses if it's busy downloading."
    else:  # site-edit
        label = str(p.get("site") or "")
        s = ops.sites().get(label)
        find, replace = str(p.get("find") or ""), str(p.get("replace") or "")
        if not s or not find:
            say(db, me, "Which site, and what exact text should change? For example: on woolheater.us change "
                        "\"Recieption\" to \"Reception\".")
            return
        found = ops.call(s["target"], "site-find", s["name"], ops.b64({"text": find}))
        matches = found.get("matches", []) if found.get("ok") else []
        if len(matches) != 1:
            where = ", ".join(f"{m['file']} ({m['count']}×)" for m in matches[:6])
            say(db, me, f"I found “{find}” {'nowhere' if not matches else 'in ' + str(len(matches)) + ' files: ' + where} on "
                        f"{label}. Use the ticket's Troubleshooting panel to pick a file, or give me more exact text.")
            return
        m0 = matches[0]
        body = {"file": m0["file"], "find": find, "replace": replace, "all": m0["count"] > 1}
        prev = ops.call(s["target"], "site-preview", s["name"], ops.b64(body))
        if not prev.get("ok"):
            say(db, me, f"I couldn't prepare that change: {prev.get('error')}")
            return
        data.update(server=s["target"], site=s["name"], label=label, sha=prev["sha"], diff=prev["diff"], **body)
        text = (f"Change {m0['count']} place(s) in `{m0['file']}` on {label}? Here's the diff; it's saved first and can "
                "be undone.")
    # no "intro" here: the planner's sentence ("Restarting sonarr…") reads as if it already happened
    say(db, me, text, kind="proposal", data=data, status="pending")


def confirm(db: Session, me: Person, msg: RockyMessage) -> None:
    if msg.person_id != me.id or msg.kind != "proposal" or msg.status != "pending":
        return
    d = msg.data
    act = d.get("action")
    payload = {"chat_id": msg.id}
    if act == "container-restart":
        payload["container"] = d.get("container")
    if act == "site-edit":
        payload.update({k: d.get(k) for k in ("site", "label", "file", "find", "replace", "sha", "all")})
        act = "site-apply"
    msg.status = "running"  # before starting: a quick run may finish (and set "done") before start() returns
    db.commit()
    run = ops.start(db, None, d.get("server"), act, me, payload)
    db.refresh(msg)
    msg.ops_run_id = run.id
    db.commit()


def run_finished(db: Session, run: OpsRun) -> None:
    """Called by ops after a confirmed change finishes: report back in the conversation."""
    msg = db.get(RockyMessage, run.payload.get("chat_id"))
    if msg is None:
        return
    res = run.result
    msg.status = "done" if run.status == "ok" else "failed"
    text = res.get("message") or ("Done." if run.status == "ok" else f"That didn't work: {res.get('error', 'no details')}")
    if run.action == "site-apply" and run.status == "ok":
        text = f"Changed `{res.get('file')}` on {run.payload.get('label')}. Undo id `{res.get('journal')}`."
    data = {"action": run.action, "results": {run.target: res}}
    db.add(RockyMessage(person_id=msg.person_id, role="rocky", kind="result", text=text, data_json=json.dumps(data)))
    db.commit()


def quick(db: Session, me: Person, act: str, server: str) -> None:
    """The buttons above the chat: run a read-only check without the model planning it."""
    if act not in ("plex-health", "server-health", "downloads", "container-status"):
        return
    db.add(RockyMessage(person_id=me.id, role="user", text=f"{LABEL[act]} ({server if server != 'both' else 'both servers'})"))
    db.commit()
    run_checks(db, me, act, server, {}, intro="Here's what I found:", explain=not triage.waiting_reason())


def resolve_container(target: str, name: str) -> str | None:
    """Docker names are case-sensitive (Wheatley has "Seerr"); match what the admin/model said case-insensitively."""
    st = ops.call(target, "container-status")
    for c in st.get("containers", []) if st.get("ok") else []:
        if c["name"].lower() == name.lower():
            return c["name"]
    return None
