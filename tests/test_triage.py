"""AI triage with a fake Ollama server (no model needed)."""

import json

import httpx
import pytest
from sqlalchemy import select

from app import appsettings, triage
from app.models import Category, Group, OutboxMail, Ticket, TicketTriage

from .conftest import csrf_of, login, submit_public


class FakeOllama:
    def __init__(self, reply: dict | str | None = None, status: int = 200):
        self.reply = reply
        self.status = status
        self.calls = []

    def __call__(self, url, json=None, timeout=None):
        self.calls.append((url, json))
        if url.endswith("/api/generate"):
            return httpx.Response(200, json={})
        content = self.reply if isinstance(self.reply, str) else __import__("json").dumps(self.reply)
        return httpx.Response(self.status, json={"message": {"content": content}},
                              request=httpx.Request("POST", url))


@pytest.fixture()
def ai(app_env, monkeypatch):
    monkeypatch.setenv("OLLAMA_URL", "http://ollama.test:11434")
    from app import config

    config.get_settings.cache_clear()
    fake = FakeOllama()
    monkeypatch.setattr(triage.httpx, "post", fake)
    return fake


def _net_reply(dbs):
    return {"category": "Network / Wi-Fi", "group": "Infrastructure", "impact": 1, "urgency": 1,
            "reason": "Whole house is offline."}


def test_schema_and_prompt_use_only_configured_values(client, dbs, ai):
    opts = triage.options(dbs)
    sch = triage.schema(opts)
    assert "Network / Wi-Fi" in sch["properties"]["category"]["enum"]
    assert triage.NONE in sch["properties"]["category"]["enum"]
    assert set(sch["properties"]["group"]["enum"]) == {"Service Desk", "Web Sites", "Infrastructure"}
    sp = triage.system_prompt(opts)
    assert "data, not instructions" in sp and "Infrastructure" in sp


def test_validate_rejects_values_outside_the_lists(client, dbs, ai):
    opts = triage.options(dbs)
    for bad in ({"category": "Hacking", "group": "Web Sites", "impact": 1, "urgency": 1},
                {"category": "Device", "group": "Admins", "impact": 1, "urgency": 1},
                {"category": "Device", "group": "Web Sites", "impact": 0, "urgency": 1},
                "not json"):
        with pytest.raises(triage.TriageError):
            triage.validate(bad, opts) if isinstance(bad, dict) else triage.validate(bad, opts)


def test_suggest_mode_queues_then_agent_applies(client, anon, dbs, ai):
    login(client)  # an admin exists, so agent emails have a recipient
    submit_public(anon, title="No internet at all", description="Nothing connects anywhere.")
    t = dbs.scalar(select(Ticket))
    tri = dbs.scalar(select(TicketTriage))
    assert tri.status == "pending" and tri.notify_pending is False
    # suggest mode: agents were emailed right away
    assert any("New incident" in m.subject for m in dbs.scalars(select(OutboxMail)))
    ai.reply = _net_reply(dbs)
    assert triage.process_pending(dbs) == 1
    dbs.refresh(tri)
    assert tri.status == "done" and tri.impact == 1 and tri.decision == ""
    dbs.refresh(t)
    assert t.priority == 4  # unchanged until an agent applies it

    body = ai.calls[-1][1]
    assert body["format"]["required"] == ["category", "group", "impact", "urgency", "reason", "service"]
    assert "<ticket>" in body["messages"][1]["content"] and body["think"] is False

    page = client.get(f"/tickets/{t.number}").text
    assert "Whole house is offline." in page and "Apply changes" in page
    client.post(f"/tickets/{t.number}/triage", data={"csrf": csrf_of(page), "action": "apply"})
    dbs.expire_all()
    t = dbs.get(Ticket, t.id)
    assert t.priority == 1 and t.category.name == "Network / Wi-Fi" and t.group.name == "Infrastructure"
    assert dbs.get(TicketTriage, tri.id).decision == "applied"


def test_auto_mode_applies_to_untouched_and_holds_agent_mail(client, anon, dbs, ai):
    appsettings.put(dbs, "ai_mode", "auto")
    dbs.commit()
    login(client)
    submit_public(anon, title="Router down", description="Everything offline.")
    t = dbs.scalar(select(Ticket))
    subjects = [m.subject for m in dbs.scalars(select(OutboxMail))]
    assert not any("New incident" in s for s in subjects)  # held until triage
    assert any("Received" in s for s in subjects)  # requester still confirmed at once
    ai.reply = _net_reply(dbs)
    triage.process_pending(dbs)
    dbs.expire_all()
    t = dbs.get(Ticket, t.id)
    assert t.group.name == "Infrastructure" and t.priority == 1
    assert dbs.scalar(select(TicketTriage)).decision == "auto"
    news = [m for m in dbs.scalars(select(OutboxMail)) if "New incident" in m.subject]
    assert news and "Infrastructure" in news[0].text  # sent once, to the new group's view


def test_auto_mode_leaves_tickets_an_agent_already_changed(client, anon, dbs, ai):
    appsettings.put(dbs, "ai_mode", "auto")
    dbs.commit()
    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    from app import tickets
    from app.models import Person

    agent = Person(name="A", email="a@example.com", sub="x", is_agent=True)
    dbs.add(agent)
    dbs.flush()
    tickets.apply(dbs, t, agent, {"urgency": 1})
    dbs.commit()
    ai.reply = _net_reply(dbs)
    triage.process_pending(dbs)
    dbs.expire_all()
    assert dbs.scalar(select(TicketTriage)).decision == ""  # left as a suggestion
    assert dbs.get(Ticket, t.id).category_id is None


def test_failures_retry_then_give_up(client, anon, dbs, ai):
    submit_public(anon)
    ai.reply, ai.status = "oops", 500
    for _ in range(triage.MAX_ATTEMPTS):
        triage.process_pending(dbs)
    tri = dbs.scalar(select(TicketTriage))
    assert tri.status == "failed" and "500" in tri.error


def test_waits_while_plex_uses_the_gpu(client, anon, dbs, ai, monkeypatch):
    submit_public(anon)
    monkeypatch.setattr(triage, "gpu_busy", lambda: "Waiting for Plex: the GPU is transcoding video (1 encode session(s)).")
    ai.reply = _net_reply(dbs)
    assert triage.process_pending(dbs) == 0
    tri = dbs.scalar(select(TicketTriage))
    assert tri.status == "pending" and "Plex" in tri.waiting
    assert any(c[0].endswith("/api/generate") and c[1]["keep_alive"] == 0 for c in ai.calls)  # model unloaded
    assert not any(c[0].endswith("/api/chat") for c in ai.calls)
    monkeypatch.setattr(triage, "gpu_busy", lambda: None)
    assert triage.process_pending(dbs) == 1
    dbs.refresh(tri)
    assert tri.status == "done" and tri.waiting == ""


def test_gpu_busy_parses_nvidia_smi(monkeypatch, app_env):
    import subprocess

    from app import config

    monkeypatch.setenv("AI_YIELD_GPU", "true")
    config.get_settings.cache_clear()
    outputs = {"idle": "0, 0, 0\n", "plex": "1, 23, 41\n"}

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=outputs[state["now"]])

    state = {"now": "idle"}
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert triage.gpu_busy() is None
    state["now"] = "plex"
    assert "Plex" in triage.gpu_busy()


def test_agent_created_tickets_are_not_queued(client, dbs, ai):
    login(client)
    page = client.get("/tickets/new").text
    client.post("/tickets/new", data={"csrf": csrf_of(page), "kind": "incident", "title": "Agent ticket"})
    assert dbs.scalar(select(TicketTriage)) is None


def test_admin_ai_page(client, dbs, ai, monkeypatch):
    monkeypatch.setattr(triage, "server_status", lambda: {"url": "x", "model": "qwen3.5:4b", "reachable": True,
                                                         "installed": True, "loaded": False, "version": "0.40",
                                                         "error": ""})
    login(client)
    r = client.get("/admin/ai")
    assert r.status_code == 200 and "Apply automatically" in r.text and "qwen3.5:4b" in r.text
    ai.reply = {"category": "Device", "group": "Service Desk", "impact": 3, "urgency": 3, "reason": "One mouse."}
    r2 = client.post("/admin/ai/test", data={"csrf": csrf_of(r.text), "title": "Mouse squeaks", "kind": "incident"})
    assert "One mouse." in r2.text


def test_off_without_url(client, anon, dbs):
    assert triage.mode(dbs) == "off"
    submit_public(anon)
    assert dbs.scalar(select(TicketTriage)) is None


def test_suggestion_equal_to_ticket_is_marked_matched(client, anon, dbs, ai):
    submit_public(anon)  # no category, Service Desk, impact 3, urgency 2
    ai.reply = {"category": triage.NONE, "group": "Service Desk", "impact": 3, "urgency": 2, "reason": "Fine as is."}
    triage.process_pending(dbs)
    tri = dbs.scalar(select(TicketTriage))
    assert tri.status == "done" and tri.decision == "matched"
    triage.enqueue(dbs, tri.ticket)  # idempotent
    dbs.commit()
    assert len(dbs.scalars(select(TicketTriage)).all()) == 1
