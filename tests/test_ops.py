"""Troubleshooting actions with the SSH transport faked (ops.call) and runs executed inline."""

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import select

from app import ops, triage
from app.models import Comment, OpsRun, Ticket, TicketTriage

from .conftest import csrf_of, login, submit_public
from .test_triage import FakeOllama


class FakeServers:
    def __init__(self):
        self.calls = []
        self.health = {"ok": True, "container": "running", "health": "healthy", "installed": "1.0",
                       "newest_beta": "1.1", "update_available": True, "local_http": 200, "public_http": 200,
                       "busy": {"known": True, "sessions": 0, "transcodes": 0},
                       "errors": {"count": 2, "recent": [{"n": 2, "msg": "Transcoder crashed"}]},
                       "findings": ["A newer PlexPass beta is available: 1.0 → 1.1."]}
        self.matches = [{"file": "index.html", "count": 1, "context": "The Recieption starts at 6"}]

    def __call__(self, target, verb, *args, timeout=None):
        self.calls.append((target, verb, args))
        if verb == "ping":
            return {"ok": True}
        if verb == "site-list":
            return {"ok": True, "sites": [{"name": "woolheater", "domains": ["woolheater.us"], "folder": "w/site"}]
                    if target == "GLaDOS" else [{"name": "catholic", "domains": ["catholic.rip"], "folder": "c"}]}
        if verb == "plex-health":
            return dict(self.health)
        if verb in ("plex-restart", "plex-update"):
            return {"ok": True, "message": "done"}
        if verb == "site-find":
            return {"ok": True, "matches": self.matches}
        if verb == "site-preview":
            return {"ok": True, "file": "index.html", "sha": "abc123",
                    "diff": "--- a/index.html\n+++ b/index.html\n@@ -1 +1 @@\n-The Recieption\n+The Reception"}
        if verb == "site-apply":
            return {"ok": True, "file": "index.html", "journal": "20261128-120000-abcdef", "git": True,
                    "diff": "-The Recieption\n+The Reception"}
        if verb == "site-revert":
            return {"ok": True, "file": "index.html"}
        return {"ok": False, "error": "unknown"}


@pytest.fixture()
def servers(app_env, monkeypatch):
    from app import config

    monkeypatch.setenv("OPS_TARGETS", "GLaDOS=root@10.10.5.10, Wheatley=root@10.20.5.5")
    config.get_settings.cache_clear()
    fake = FakeServers()
    monkeypatch.setattr(ops, "call", fake)
    monkeypatch.setattr(ops._pool, "submit", lambda fn, *a: fn(*a))  # run inline
    ops._sites_cache.update(at=0.0, sites={})
    return fake


def test_targets_and_off_by_default(app_env):
    from app import config

    config.get_settings.cache_clear()
    assert not ops.enabled()


def test_targets_parse(servers):
    assert ops.targets() == {"GLaDOS": "root@10.10.5.10", "Wheatley": "root@10.20.5.5"}
    assert set(ops.sites()) == {"woolheater.us", "catholic.rip"}


def test_plex_ticket_triggers_automatic_check_on_every_server(client, anon, dbs, servers, monkeypatch):
    monkeypatch.setenv("OLLAMA_URL", "http://ollama.test:11434")
    from app import config

    config.get_settings.cache_clear()
    fake = FakeOllama({"category": "Media / streaming", "group": "Infrastructure", "impact": 2, "urgency": 2,
                       "reason": "Plex problem.", "service": "plex", "site": "none"})
    monkeypatch.setattr(triage.httpx, "post", fake)
    login(client)
    submit_public(anon, title="Plex keeps stopping", description="Movies stop after 5 minutes.")
    # the triage schema offers the sites from both servers
    triage.process_pending(dbs)
    body = [c for c in fake.calls if c[0].endswith("/api/chat")][0][1]
    assert set(body["format"]["properties"]["site"]["enum"]) == {"woolheater.us", "catholic.rip", "none"}
    tri = dbs.scalar(select(TicketTriage))
    assert tri.service == "plex"
    runs = dbs.scalars(select(OpsRun).where(OpsRun.action == "plex-health")).all()
    assert {r.target for r in runs} == {"GLaDOS", "Wheatley"} and all(r.auto and r.status == "ok" for r in runs)
    notes = [c.body for c in dbs.scalars(select(Comment).where(Comment.internal.is_(True)))]
    assert any("automatic check on GLaDOS" in n and "Transcoder crashed" in n for n in notes)
    # advice: the second model call (Plex advice) used the fake reply, which isn't a valid advice; rules decide
    assert json.loads(runs[0].result_json)["advice"]["action"] in ("update", "none", "restart")
    page = client.get(f"/tickets/{tri.ticket.number}").text
    assert "Troubleshooting" in page and "A newer PlexPass beta is available" in page


def test_rule_advice():
    assert ops.rule_advice({"container": "exited"})["action"] == "restart"
    assert ops.rule_advice({"container": "running", "health": "healthy", "local_http": 200,
                            "update_available": True, "newest_beta": "2"})["action"] == "update"
    assert ops.rule_advice({"container": "running", "health": "healthy", "local_http": 200})["action"] == "none"


def test_agent_restart_and_update_pass_ticket_ref(client, anon, dbs, servers):
    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    login(client)
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    client.post(f"/tickets/{t.number}/ops", data={"csrf": c, "action": "plex-restart", "target": "Wheatley"})
    client.post(f"/tickets/{t.number}/ops", data={"csrf": c, "action": "plex-update", "target": "GLaDOS"})
    assert ("Wheatley", "plex-restart", (t.number,)) in servers.calls
    assert ("GLaDOS", "plex-update", (t.number,)) in servers.calls
    r = client.post(f"/tickets/{t.number}/ops", data={"csrf": c, "action": "rm-rf", "target": "GLaDOS"})
    assert r.status_code == 400
    r = client.post(f"/tickets/{t.number}/ops", data={"csrf": c, "action": "plex-health", "target": "Evil"})
    assert r.status_code == 400


def test_requesters_cannot_run_actions(client, anon, dbs, servers):
    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    page = anon.get(f"/t/{t.number}").text
    r = anon.post(f"/tickets/{t.number}/ops", data={"csrf": csrf_of(page), "action": "plex-restart",
                                                    "target": "GLaDOS"}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)
    assert not any(v == "plex-restart" for _, v, _ in servers.calls)


def test_site_edit_flow(client, anon, dbs, servers, monkeypatch):
    submit_public(anon, title="Typo on the wedding site", description="It says Recieption.")
    t = dbs.scalar(select(Ticket))
    login(client)
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    monkeypatch.setattr(ops, "draft_site_edit", lambda db, tk, label: {"find": "Recieption", "replace": "Reception",
                                                                        "note": "Fix the typo."})
    client.post(f"/tickets/{t.number}/site", data={"csrf": c, "step": "draft", "site": "woolheater.us"})
    page = client.get(f"/tickets/{t.number}").text
    assert "+The Reception" in page and "Apply to woolheater.us" in page and "Fix the typo." in page
    find_call = [x for x in servers.calls if x[1] == "site-find"][0]
    assert find_call[0] == "GLaDOS" and find_call[2][0] == "woolheater"
    client.post(f"/tickets/{t.number}/site", data={"csrf": c, "step": "apply", "site": "woolheater.us",
                                                   "file": "index.html", "find": "Recieption",
                                                   "replace": "Reception", "sha": "abc123"})
    apply_call = [x for x in servers.calls if x[1] == "site-apply"][0]
    payload = json.loads(__import__("base64").urlsafe_b64decode(apply_call[2][1]))
    assert payload == {"file": "index.html", "find": "Recieption", "replace": "Reception", "sha": "abc123",
                       "ref": t.number, "all": False}
    run = dbs.scalar(select(OpsRun).where(OpsRun.action == "site-apply"))
    assert run.status == "ok"
    page = client.get(f"/tickets/{t.number}").text
    assert "Undo" in page and "Apply to woolheater.us" not in page  # draft closed after apply
    client.post(f"/tickets/{t.number}/site", data={"csrf": c, "step": "undo", "run": str(run.id),
                                                   "site": "woolheater.us"})
    assert ("GLaDOS", "site-revert", ("20261128-120000-abcdef",)) in servers.calls


def test_site_text_in_several_files_asks_agent_to_pick(client, anon, dbs, servers):
    servers.matches = [{"file": "a.html", "count": 1, "context": "x"}, {"file": "b.html", "count": 2, "context": "y"}]
    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    login(client)
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    client.post(f"/tickets/{t.number}/site", data={"csrf": c, "step": "find", "site": "catholic.rip",
                                                   "find": "Mass times", "replace": "Liturgy times"})
    page = client.get(f"/tickets/{t.number}").text
    assert "Found in 2 file(s)" in page and "Apply to" not in page
    assert not any(v == "site-preview" for _, v, _ in servers.calls)


def test_unknown_site_is_refused(client, anon, dbs, servers):
    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    login(client)
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    r = client.post(f"/tickets/{t.number}/site", data={"csrf": c, "step": "find", "site": "evil.example",
                                                       "find": "x", "replace": "y"})
    assert r.status_code == 400


def test_interrupted_runs_are_marked_failed(client, dbs, servers):
    dbs.add(OpsRun(target="GLaDOS", action="plex-update", status="running"))
    dbs.commit()
    ops.recover_interrupted(dbs)
    r = dbs.scalar(select(OpsRun))
    assert r.status == "failed" and "Interrupted" in r.result_json


def test_admin_page_lists_servers(client, servers):
    login(client)
    page = client.get("/admin/checks").text
    assert "Servers" in page and "Answering" in page and "woolheater.us" in page and "catholic.rip" in page


def test_text_in_several_places_of_one_file_offers_every_place(client, anon, dbs, servers):
    servers.matches = [{"file": "index.php", "count": 7, "context": "technology tinkerer"}]
    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    login(client)
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    client.post(f"/tickets/{t.number}/site", data={"csrf": c, "step": "find", "site": "woolheater.us",
                                                   "find": "technology tinkerer", "replace": "technology enthusiast"})
    prev = [x for x in servers.calls if x[1] == "site-preview"][-1]
    body = json.loads(__import__("base64").urlsafe_b64decode(prev[2][1]))
    assert body["all"] is True and body["file"] == "index.php"
    client.post(f"/tickets/{t.number}/site", data={"csrf": c, "step": "apply", "site": "woolheater.us", "all": "on",
                                                   "file": "index.php", "find": "technology tinkerer",
                                                   "replace": "technology enthusiast", "sha": "abc123"})
    app_call = [x for x in servers.calls if x[1] == "site-apply"][-1]
    assert json.loads(__import__("base64").urlsafe_b64decode(app_call[2][1]))["all"] is True


def test_scanner_paths_are_not_site_problems():
    """The helper's PROBE pattern: scanner requests stay out of site reports, real missing files stay in."""
    php = (Path(__file__).parent.parent / "ops" / "tt-ops.php").read_text()
    probe = re.compile(re.search(r"const PROBE = '#(.+)#i';", php).group(1), re.I)
    for path in ("/info.php", "/info.php.bak", "/phpinfo.php", "/_profiler/phpinfo", "/_profiler/open", "/.env"):
        assert probe.search(path), path
    for path in ("/favicon.ico", "/robots.txt", "/about.php", "/info/", "/saints/profile.html"):
        assert not probe.search(path), path
