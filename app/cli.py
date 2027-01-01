"""Command line for Rocky, for scripts and for Claude sessions on the servers (saves reading raw command output).

    python -m app.cli check downloads [--server GLaDOS|Wheatley|both]
    python -m app.cli check server-health | plex | containers | container NAME | site SITE [--server …]
    python -m app.cli ask "is anything stuck downloading?"       read-only questions; changes are only proposed
    python -m app.cli ask "restart sonarr on glados" --yes          run an allowlisted change (change-logged)
    add --json for raw results

`check` never uses the model: it prints the helper's own findings, so it is deterministic. `ask` uses the local
model (and waits for Plex like everything else); treat its prose as a summary and use `check` when precision
matters. Exit codes: 0 ok, 1 error, 2 bad usage, 3 a change was proposed but not confirmed (use --yes).
On the host: /mnt/cache/appdata/tickettaker-ops/rocky (docker exec wrapper).
"""

import argparse
import json
import sys

from sqlalchemy import select

from . import ops, rocky, triage
from .db import SessionLocal
from .models import OpsRun, Person, RockyMessage

CHECKS = {"downloads": "downloads", "server-health": "server-health", "health": "server-health",
          "plex": "plex-health", "containers": "container-status", "container": "container-status",
          "site": "site-errors", "site-errors": "site-errors"}
CLI_NAME = "Claude for Ryan"  # approver shown in the change log for changes made from the command line


def cli_person(db) -> Person:
    p = db.scalar(select(Person).where(Person.sub == "cli:claude"))
    if p is None:
        p = Person(name=CLI_NAME, sub="cli:claude", is_agent=False, is_admin=False, notify=False, is_active=False)
        db.add(p)
        db.commit()
    return p


def print_results(act: str, results: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(results, indent=1, ensure_ascii=False))
        return
    for server, r in results.items():
        print(f"[{server}]")
        print(rocky.digest(act, r) if isinstance(r, dict) else r)


def cmd_check(args) -> int:
    act = CHECKS.get(args.what)
    if act is None:
        print(f"unknown check {args.what!r}; one of: {', '.join(sorted(CHECKS))}", file=sys.stderr)
        return 2
    targets = list(ops.targets())
    servers = targets if args.server in ("both", None) else [args.server]
    if any(s not in targets for s in servers):
        print(f"unknown server; one of: {', '.join(targets)}, both", file=sys.stderr)
        return 2
    results = {}
    if act == "site-errors":
        s = ops.sites().get(args.arg or "")
        if not s:
            print(f"unknown site; one of: {', '.join(sorted(ops.sites()))}", file=sys.stderr)
            return 2
        results[args.arg] = ops.call(s["target"], "site-errors", s["name"])
    else:
        for t in servers:
            if act == "container-status" and args.arg:
                real = rocky.resolve_container(t, args.arg)
                if real is None:
                    if len(servers) == 1:
                        results[t] = {"ok": False, "error": f"no container {args.arg!r}"}
                    continue
                results[t] = ops.call(t, act, real)
            else:
                results[t] = ops.call(t, act)
    print_results(act, results, args.json)
    return 0 if results and all(r.get("ok") for r in results.values()) else 1


def cmd_ask(args) -> int:
    with SessionLocal() as db:
        me = cli_person(db)
        last = db.scalar(select(RockyMessage.id).where(RockyMessage.person_id == me.id)
                         .order_by(RockyMessage.id.desc()).limit(1)) or 0
        rocky.handle(db, me, " ".join(args.question))
        new = db.scalars(select(RockyMessage).where(RockyMessage.person_id == me.id, RockyMessage.id > last,
                                                    RockyMessage.role == "rocky").order_by(RockyMessage.id)).all()
        code = 0
        for m in new:
            print(m.text)
            if m.kind == "result" and m.data.get("results"):
                if args.json:
                    print(json.dumps(m.data["results"], indent=1, ensure_ascii=False))
                else:
                    print_results(m.data.get("action", ""), m.data["results"], False)
            if m.kind == "proposal":
                if m.data.get("diff"):
                    print(m.data["diff"])
                if not args.yes:
                    print("(proposed, not done: re-run with --yes to confirm)")
                    code = 3
                    continue
                code = confirm_now(db, me, m)
        return code


def confirm_now(db, me: Person, m: RockyMessage) -> int:
    """Run a confirmed change synchronously (the web app uses a background pool; a CLI process would exit first)."""
    d = m.data
    act = "site-apply" if d.get("action") == "site-edit" else d.get("action")
    payload = {"chat_id": m.id}
    if act == "container-restart":
        payload["container"] = d.get("container")
    if act == "site-apply":
        payload.update({k: d.get(k) for k in ("site", "label", "file", "find", "replace", "sha", "all")})
    m.status = "running"
    run = OpsRun(target=d.get("server"), action=act, payload_json=json.dumps(payload), status="running",
                 started_by_id=me.id)
    db.add(run)
    db.commit()
    ops._execute(run.id)
    db.expire_all()
    run = db.get(OpsRun, run.id)
    res = run.result
    print(res.get("message") or ("done" if run.status == "ok" else f"failed: {res.get('error')}"))
    return 0 if run.status == "ok" else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="rocky", description="Ask Rocky from the command line.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="deterministic check (no model)")
    c.add_argument("what")
    c.add_argument("arg", nargs="?", help="container name or site domain")
    c.add_argument("--server", default="both")
    c.add_argument("--json", action="store_true")
    a = sub.add_parser("ask", help="ask in plain words (uses the model: Claude, or the local one)")
    a.add_argument("question", nargs="+")
    a.add_argument("--yes", action="store_true", help="confirm a proposed change")
    a.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not ops.enabled():
        print("OPS_TARGETS is not set", file=sys.stderr)
        return 1
    if args.cmd == "check":
        return cmd_check(args)
    if not triage.get_settings().ai_configured:
        print("ask needs a model (ANTHROPIC_API_KEY or OLLAMA_URL); use check", file=sys.stderr)
        return 1
    return cmd_ask(args)


if __name__ == "__main__":
    sys.exit(main())
