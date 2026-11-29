"""Ask Rocky console + change-log entries, with the servers and the model faked."""

import base64
import json

import httpx
import pytest
from sqlalchemy import select

from app import ops, triage
from app.models import RockyMessage

from .conftest import csrf_of, login, submit_public


class Servers:
    def __init__(self):
        self.calls = []

    def __call__(self, target, verb, *args, timeout=None):
        self.calls.append((target, verb, args))
        if verb == "ping":
            return {"ok": True}
        if verb == "site-list":
            return {"ok": True, "sites": [{"name": "woolheater", "domains": ["woolheater.us"], "folder": "w",
                                           "description": "Wedding website"}] if target == "GLaDOS" else []}
        if verb == "container-status":
            if args:
                return {"ok": True, "container": {"name": args[0], "state": "running", "health": "healthy",
                                                  "restarts": 0, "started": "2026-11-28"},
                        "log_issue_count": 1, "log_issues": ["[Warn] rss sync"], "window": "last 6 h"}
            return {"ok": True, "containers": [{"name": "sonarr", "state": "running", "restartable": True},
                                               {"name": "authentik-server-1", "state": "running", "restartable": False}],
                    "problems": []}
        if verb == "server-health":
            return {"ok": True, "findings": ["Server looks healthy."], "array": {"state": "STARTED"}}
        if verb == "plex-health":
            return {"ok": True, "findings": ["Plex looks healthy."], "installed": "1.0", "busy": {"sessions": 0}}
        if verb == "container-restart":
            return {"ok": True, "container": args[0], "seconds": 9, "message": f"{args[0]} restarted after 9 s."}
        if verb == "plex-restart":
            return {"ok": True, "seconds": 20, "message": "Plex restarted after 20 s."}
        if verb == "site-find":
            return {"ok": True, "matches": [{"file": "index.html", "count": 2, "context": "Recieption"}]}
        if verb == "site-preview":
            return {"ok": True, "sha": "s1", "count": 2, "diff": "-Recieption\n+Reception"}
        if verb == "site-apply":
            return {"ok": True, "file": "index.html", "journal": "20261128-120000-abcdef", "git": True}
        if verb == "changelog":
            return {"ok": True, "title": "### …"}
        return {"ok": False, "error": "unknown"}

    def changelog(self):
        return [json.loads(base64.urlsafe_b64decode(a[0])) for t, v, a in self.calls if v == "changelog"]


class Planner:
    """Fake model: the next planned action is set by the test; explanations are canned."""

    def __init__(self):
        self.next = {"action": "answer", "server": "both", "reply": "Hello."}

    def __call__(self, url, json=None, timeout=None):
        props = json["format"]["properties"]
        if "action" in props and "answer" in props["action"].get("enum", []):
            out = self.next
        elif list(props) == ["text"]:
            out = {"text": "All good: nothing needs attention."}
        else:
            out = {}
        return httpx.Response(200, json={"message": {"content": __import__("json").dumps(out)}},
                              request=httpx.Request("POST", url))


@pytest.fixture()
def env(app_env, monkeypatch):
    from app import config

    monkeypatch.setenv("OPS_TARGETS", "GLaDOS=root@10.10.5.10,Wheatley=root@10.20.5.5")
    monkeypatch.setenv("OLLAMA_URL", "http://ollama.test:11434")
    config.get_settings.cache_clear()
    s = Servers()
    monkeypatch.setattr(ops, "call", s)
    monkeypatch.setattr(ops._pool, "submit", lambda fn, *a: fn(*a))
    ops._sites_cache.update(at=0.0, sites={})
    p = Planner()
    monkeypatch.setattr(triage.httpx, "post", p)
    return s, p


def test_admin_only(client, env):
    login(client, "Ann Agent", role="agent")
    assert client.get("/rocky").status_code == 403


def test_quick_check_and_chat_check(client, dbs, env):
    servers, planner = env
    login(client)
    page = client.get("/rocky").text
    assert "Ask Rocky" in page
    c = csrf_of(page)
    client.post("/rocky/quick", data={"csrf": c, "action": "server-health", "server": "both"})
    assert {(t, v) for t, v, _ in servers.calls if v == "server-health"} == {("GLaDOS", "server-health"),
                                                                            ("Wheatley", "server-health")}
    planner.next = {"action": "container-status", "server": "GLaDOS", "container": "sonarr", "reply": "Checking."}
    client.post("/rocky", data={"csrf": c, "q": "is sonarr ok on glados?"})
    assert ("GLaDOS", "container-status", ("sonarr",)) in servers.calls
    page = client.get("/rocky").text
    assert "All good: nothing needs attention." in page and "sonarr: running" in page
    assert servers.changelog() == []  # checks are not logged


def test_restart_needs_confirm_and_is_change_logged(client, dbs, env):
    servers, planner = env
    login(client, "Ryan Bibby")
    c = csrf_of(client.get("/rocky").text)
    planner.next = {"action": "container-restart", "server": "GLaDOS", "container": "sonarr", "reply": "Sure."}
    client.post("/rocky", data={"csrf": c, "q": "restart sonarr on glados"})
    assert not any(v == "container-restart" for _, v, _ in servers.calls)  # nothing ran yet
    prop = dbs.scalar(select(RockyMessage).where(RockyMessage.kind == "proposal"))
    assert prop.status == "pending" and "Restart `sonarr` on GLaDOS" in prop.text
    client.post(f"/rocky/{prop.id}/confirm", data={"csrf": c})
    assert ("GLaDOS", "container-restart", ("sonarr",)) in servers.calls
    entry = servers.changelog()[0]
    assert entry["server"] == "GLaDOS" and entry["action"] == "container-restart" and entry["via"] == "rocky"
    assert entry["by"] == "Ryan Bibby" and entry["container"] == "sonarr" and entry["outcome"] == "ok"
    dbs.expire_all()
    assert dbs.get(RockyMessage, prop.id).status == "done"
    assert "sonarr restarted after 9 s." in client.get("/rocky").text


def test_restart_refused_when_not_allowlisted(client, dbs, env):
    servers, planner = env
    login(client)
    c = csrf_of(client.get("/rocky").text)
    planner.next = {"action": "container-restart", "server": "GLaDOS", "container": "authentik-server-1",
                    "reply": "Ok."}
    client.post("/rocky", data={"csrf": c, "q": "restart authentik"})
    assert dbs.scalar(select(RockyMessage).where(RockyMessage.kind == "proposal")) is None
    assert "can't restart" in client.get("/rocky").text


def test_site_edit_proposal_with_diff(client, dbs, env):
    servers, planner = env
    login(client)
    c = csrf_of(client.get("/rocky").text)
    planner.next = {"action": "site-edit", "server": "GLaDOS", "site": "woolheater.us", "find": "Recieption",
                    "replace": "Reception", "reply": "Here's the change."}
    client.post("/rocky", data={"csrf": c, "q": "fix Recieption on the wedding site"})
    prop = dbs.scalar(select(RockyMessage).where(RockyMessage.kind == "proposal"))
    assert "+Reception" in client.get("/rocky").text
    client.post(f"/rocky/{prop.id}/confirm", data={"csrf": c})
    apply_call = next(a for t, v, a in servers.calls if v == "site-apply")
    body = json.loads(base64.urlsafe_b64decode(apply_call[1]))
    assert body["all"] is True and body["sha"] == "s1" and body["file"] == "index.html"
    entry = servers.changelog()[0]
    assert entry["action"] == "site-apply" and entry["site"] == "woolheater.us" and entry["journal"]


def test_ticket_panel_changes_are_change_logged_too(client, anon, dbs, env):
    servers, _ = env
    submit_public(anon)
    login(client, "Ryan Bibby")
    from app.models import Ticket

    t = dbs.scalar(select(Ticket))
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    client.post(f"/tickets/{t.number}/ops", data={"csrf": c, "action": "plex-restart", "target": "Wheatley"})
    entry = servers.changelog()[0]
    assert entry == {**entry, "server": "Wheatley", "action": "plex-restart", "via": "ticket", "ref": t.number,
                     "by": "Ryan Bibby", "seconds": 20}
    client.post(f"/tickets/{t.number}/ops", data={"csrf": c, "action": "plex-health", "target": "Wheatley"})
    assert len(servers.changelog()) == 1  # the check isn't logged


def test_waits_for_plex(client, dbs, env, monkeypatch):
    login(client)
    c = csrf_of(client.get("/rocky").text)
    monkeypatch.setattr(triage, "gpu_busy", lambda: "Waiting for Plex: the GPU is transcoding video.")
    client.post("/rocky", data={"csrf": c, "q": "how's plex?"})
    assert "staying off the GPU" in client.get("/rocky").text


def test_container_names_match_case_insensitively(client, dbs, env, monkeypatch):
    servers, planner = env
    orig = servers.__call__

    def with_seerr(target, verb, *args, timeout=None):
        if verb == "container-status" and not args and target == "Wheatley":
            servers.calls.append((target, verb, args))
            return {"ok": True, "containers": [{"name": "Seerr", "state": "running", "restartable": True}]}
        return orig(target, verb, *args, timeout=timeout)

    monkeypatch.setattr(ops, "call", with_seerr)
    login(client)
    c = csrf_of(client.get("/rocky").text)
    planner.next = {"action": "container-restart", "server": "Wheatley", "container": "seerr", "reply": "Ok."}
    client.post("/rocky", data={"csrf": c, "q": "restart seerr on wheatley"})
    prop = dbs.scalar(select(RockyMessage).where(RockyMessage.kind == "proposal"))
    assert prop is not None and prop.data["container"] == "Seerr"
