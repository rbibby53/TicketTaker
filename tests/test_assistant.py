"""The assistant (Rocky) with a fake model that answers by question type."""

import json

import httpx
import pytest
from sqlalchemy import select

from app import appsettings, assistant, triage
from app.models import AssistantReply, Comment, KbArticle, OutboxMail, Ticket

from .conftest import csrf_of, login, submit_public


class SmartOllama:
    """Replies according to the JSON schema it's asked for."""

    def __init__(self):
        self.answer = {"answers": True, "article": None, "confidence": "high",
                       "reply": "Choose Home-Guest in your Wi-Fi list and use the password on the card by the router. "
                                "See https://evil.example/phish for more."}
        self.calls = []

    def __call__(self, url, json=None, timeout=None):
        self.calls.append(json)
        if url.endswith("/api/generate"):
            return httpx.Response(200, json={})
        props = json["format"]["properties"]
        if "answers" in props:
            out = dict(self.answer)
            if out["article"] is None:
                out["article"] = props["article"]["enum"][0]
        elif "cited" in props:
            ids = props["cited"]["items"]["enum"]
            out = {"reply": "Thanks for the details. Could you try the wired port and tell us if it still buffers?",
                   "note": f"Likely Wi-Fi on that TV [{ids[0]}].", "cited": ids[:2]}
        else:
            out = {"category": "Network / Wi-Fi", "group": "Infrastructure", "impact": 3, "urgency": 2,
                   "reason": "Wi-Fi question.", "service": "other"}
        return httpx.Response(200, json={"message": {"content": __import__("json").dumps(out)}},
                              request=httpx.Request("POST", url))


@pytest.fixture()
def llm(app_env, monkeypatch):
    monkeypatch.setenv("OLLAMA_URL", "http://ollama.test:11434")
    from app import config

    config.get_settings.cache_clear()
    fake = SmartOllama()
    monkeypatch.setattr(triage.httpx, "post", fake)
    return fake


def _kb(dbs, title="Connect to the guest Wi-Fi", visibility="public"):
    a = KbArticle(number=f"KB{dbs.query(KbArticle).count() + 2000:07d}", title=title,
                  summary="Network name and password", body="Choose Home-Guest. The password is on the card.",
                  category="Network", visibility=visibility, state="published")
    dbs.add(a)
    dbs.commit()
    return a


def _run(dbs):
    triage.process_pending(dbs)
    while assistant.process_pending(dbs):
        pass


def test_named_bot_answers_from_kb_and_requester_can_confirm(client, anon, dbs, llm):
    appsettings.put(dbs, "assistant_name", "Rocky")
    dbs.commit()
    art = _kb(dbs)
    login(client)
    submit_public(anon, title="How do I connect to the guest wifi?", description="Visitors need the guest Wi-Fi.")
    _run(dbs)
    t = dbs.scalar(select(Ticket))
    bot_comments = [c for c in t.comments if c.author and c.author.is_bot]
    assert len(bot_comments) == 1 and not bot_comments[0].internal
    body = bot_comments[0].body
    assert bot_comments[0].author.name == "Rocky" and "automated assistant" in body
    assert f"/kb/{art.number}" in body and "evil.example" not in body and "(link removed)" in body
    mails = [m for m in dbs.scalars(select(OutboxMail)) if m.to_addr == "pat@example.com"]
    assert any("New reply" in m.subject for m in mails)

    page = anon.get(f"/t/{t.number}").text
    assert "This solved it" in page and "Automated assistant" in page
    anon.post(f"/t/{t.number}/comment", data={"csrf": csrf_of(page), "action": "solved", "body": ""})
    dbs.expire_all()
    t = dbs.get(Ticket, t.id)
    assert t.state == "resolved" and art.number in t.resolution_notes


def test_no_answer_when_not_confident_or_article_not_public(client, anon, dbs, llm):
    _kb(dbs, visibility="agents")
    login(client)
    submit_public(anon, title="How do I connect to the guest wifi?", description="Guest Wi-Fi please.")
    _run(dbs)
    t = dbs.scalar(select(Ticket))
    assert not [c for c in t.comments if c.author and c.author.is_bot]
    _kb(dbs)  # now a public one exists, but the model isn't sure
    llm.answer["confidence"] = "medium"
    assistant.enqueue(dbs, t, kind="answer")
    dbs.commit()
    _run(dbs)
    dbs.expire_all()
    assert not [c for c in dbs.get(Ticket, t.id).comments if c.author and c.author.is_bot]


def test_no_auto_answer_after_a_person_replied(client, anon, dbs, llm):
    _kb(dbs)
    login(client)
    submit_public(anon, title="guest wifi", description="How do I connect to guest wifi")
    t = dbs.scalar(select(Ticket))
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    client.post(f"/tickets/{t.number}/comment", data={"csrf": c, "visibility": "public", "body": "On it."})
    _run(dbs)
    dbs.expire_all()
    assert not [x for x in dbs.get(Ticket, t.id).comments if x.author and x.author.is_bot]


def test_agent_draft_cites_evidence_and_can_be_used(client, anon, dbs, llm):
    _kb(dbs, title="Fix buffering in Plex")
    login(client)
    # a past, resolved ticket about the same thing
    submit_public(anon, title="Plex buffering on the TV", description="Buffering every few minutes on the TV.",
                  email="old@example.com")
    old = dbs.scalar(select(Ticket))
    from app import tickets as tk

    tk.apply(dbs, old, None, {"state": "resolved", "resolution_code": "solved",
                              "resolution_notes": "TV was on weak Wi-Fi; moved it to the wired port."})
    dbs.commit()
    appsettings.put(dbs, "assistant_answers", False)
    dbs.commit()
    submit_public(anon, title="Plex keeps buffering on the TV", description="Movies buffer on the living room TV.",
                  email="new@example.com")
    _run(dbs)
    t = dbs.scalars(select(Ticket).order_by(Ticket.id.desc())).first()
    r = assistant.latest(dbs, t.id)
    assert r.status == "done" and r.body and "[E1]" in r.note
    types = {e["type"] for e in r.evidence}
    assert {"kb", "ticket"} <= types
    past = next(e for e in r.evidence if e["type"] == "ticket")
    assert past["ref"] == old.number and "wired port" in past["detail"]
    page = client.get(f"/tickets/{t.number}").text
    assert "Suggested reply" in page and "Use as reply" in page and old.number in page
    used = client.get(f"/tickets/{t.number}?use_draft={r.id}").text
    assert "Could you try the wired port" in used.split('id="body"')[1][:400]
    dbs.expire_all()
    assert dbs.get(AssistantReply, r.id).decision == "used"


def test_waits_for_plex_like_triage(client, anon, dbs, llm, monkeypatch):
    login(client)
    submit_public(anon)
    triage.process_pending(dbs)
    monkeypatch.setattr(triage, "gpu_busy", lambda: "Waiting for Plex: the GPU is transcoding video.")
    assert assistant.process_pending(dbs) == 0
    r = dbs.scalar(select(AssistantReply))
    assert r.status == "pending" and "Plex" in r.waiting


def test_rename_in_admin(client, dbs, llm):
    login(client)
    page = client.get("/admin/ai").text
    assert 'value="Rocky"' in page
    client.post("/admin/ai/assistant", data={"csrf": csrf_of(page), "assistant_name": "Atlas",
                                             "assistant_answers": "on", "assistant_drafts": "on"})
    dbs.expire_all()
    assert assistant.name(dbs) == "Atlas" and assistant.bot(dbs).name == "Atlas"


def test_off_without_model(client, anon, dbs):
    submit_public(anon)
    assert not assistant.enabled(dbs)
    assert dbs.scalar(select(AssistantReply)) is None


def test_draft_cites_site_error_logs(client, anon, dbs, llm, monkeypatch):
    """The real ops.call allowlist must let site-errors through (it once didn't)."""
    from app import config, ops

    monkeypatch.setenv("OPS_TARGETS", "GLaDOS=root@10.10.5.10")
    config.get_settings.cache_clear()
    calls = []

    def fake_run(cmd, **kw):
        import subprocess

        verb = cmd[cmd.index("root@10.10.5.10") + 1]
        calls.append(verb)
        out = {"site-list": {"ok": True, "sites": [{"name": "woolheater", "domains": ["woolheater.us"],
                                                    "folder": "w/site", "description": "Wedding website"}]},
               "site-errors": {"ok": True, "findings": ["2 server error(s) (5xx) in the last 24 h."],
                               "status": {"5xx": 2}, "top_4xx": ["2× 404 /sitemap.xml"],
                               "recent_5xx": ["28/Nov/2026:10:00 POST /rsvp → 502"], "error_log": []}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out.get(verb, {"ok": False})), stderr="")

    monkeypatch.setattr(ops.subprocess, "run", fake_run)
    ops._sites_cache.update(at=0.0, sites={})
    appsettings.put(dbs, "assistant_answers", False)
    dbs.commit()
    login(client)
    submit_public(anon, title="RSVP form broken", description="The RSVP page gives an error.")
    t = dbs.scalar(select(Ticket))
    triage.process_pending(dbs)
    t.triage.site = "woolheater.us"
    dbs.commit()
    while assistant.process_pending(dbs):
        pass
    r = assistant.latest(dbs, t.id)
    site = [e for e in r.evidence if e["type"] == "site"]
    assert "site-errors" in calls and site and "POST /rsvp → 502" in site[0]["detail"]


def test_only_our_links_is_not_fooled_by_lookalike_hosts(app_env):
    base = "http://testserver"
    keep = f"See {base}/kb/KB0002000, or {base}."
    assert assistant._only_our_links(keep) == keep
    for bad in (f"{base}.evil.example/kb/KB0002000", f"{base}@evil.example/x", f"{base}:1@evil.example/x",
                "https://evil.example/x"):
        assert assistant._only_our_links(f"Sign in at {bad} now") == "Sign in at (link removed) now"
    assert "evil.example" not in assistant._only_our_links("Sign in [here](//evil.example/login) now")


# ------------------------------------------------------------------ knowledge-base drafts from resolved tickets


def _resolved(client, anon, dbs, notes="The TV was on weak Wi-Fi. Moved it to the wired port and the buffering stopped."):
    from app import tickets as tk

    submit_public(anon, title="Plex buffering on the TV", description="Buffering every few minutes, I'm pat@example.com.",
                  email="pat@example.com")
    t = dbs.scalars(select(Ticket).order_by(Ticket.id.desc())).first()
    tk.apply(dbs, t, None, {"state": "resolved", "resolution_code": "solved", "resolution_notes": notes})
    dbs.commit()
    return t


def _kb_reply(llm, **over):
    real = llm.__call__

    def fake(url, json=None, timeout=None):
        if json and "worth" in json.get("format", {}).get("properties", {}):
            llm.calls.append(json)
            out = {"worth": True, "why": "", "title": "Plex buffers on a TV that is on Wi-Fi",
                   "summary": "Move the TV to a wired port.", "category": "General",
                   "body": "## Problem\nVideo stops to buffer every few minutes.\n\n## Fix\n1. Plug the TV into the "
                           "wired port.\n2. Play the video again.\n\nAsk pat@example.com or see https://evil.example/x"}
            out.update(over)
            return httpx.Response(200, json={"message": {"content": __import__("json").dumps(out)}},
                                  request=httpx.Request("POST", url))
        return real(url, json=json, timeout=timeout)

    return fake


def test_kb_draft_from_resolved_ticket_is_a_private_draft(client, anon, dbs, llm, monkeypatch):
    monkeypatch.setattr(triage.httpx, "post", _kb_reply(llm))
    login(client)
    t = _resolved(client, anon, dbs)
    page = client.get(f"/tickets/{t.number}").text
    assert "Draft a knowledge-base article" in page
    r = client.post(f"/tickets/{t.number}/kb-draft", data={"csrf": csrf_of(client.get(f"/tickets/{t.number}").text)},
                    follow_redirects=False)
    assert r.status_code == 303 and "/kb/KB" in r.headers["location"] and r.headers["location"].endswith("/edit")
    a = dbs.scalars(select(KbArticle).order_by(KbArticle.id.desc())).first()
    assert a.state == "draft" and a.visibility == "agents" and a.published_at is None
    assert "wired port" in a.body and "pat@example.com" not in a.body and "evil.example" not in a.body
    sent = llm.calls[-1]["messages"][1]["content"]
    assert "pat@example.com" not in sent and "wired port" in sent  # addresses are cut before the model sees them
    assert anon.get(f"/kb/{a.number}").status_code in (303, 403, 404)  # not public
    assert f"Drafted {a.number}" in client.get(f"/tickets/{t.number}").text


def test_kb_draft_says_no_when_the_ticket_teaches_nothing(client, anon, dbs, llm, monkeypatch):
    monkeypatch.setattr(triage.httpx, "post", _kb_reply(llm, worth=False, why="It fixed itself."))
    login(client)
    t = _resolved(client, anon, dbs, notes="Went away by itself.")
    before = dbs.query(KbArticle).count()
    r = client.post(f"/tickets/{t.number}/kb-draft", data={"csrf": csrf_of(client.get(f"/tickets/{t.number}").text)})
    assert "No article drafted: It fixed itself." in r.text
    assert dbs.query(KbArticle).count() == before


def test_kb_draft_needs_a_resolved_ticket_and_an_agent(client, anon, dbs, llm):
    login(client)
    submit_public(anon, title="Printer offline", description="It says offline.", email="sam@example.com")
    t = dbs.scalars(select(Ticket).order_by(Ticket.id.desc())).first()
    assert "Draft a knowledge-base article" not in client.get(f"/tickets/{t.number}").text
    r = client.post(f"/tickets/{t.number}/kb-draft", data={"csrf": csrf_of(client.get(f"/tickets/{t.number}").text)})
    assert r.status_code == 400
    mine = csrf_of(anon.get(f"/t/{t.number}").text)  # the requester, signed out: a valid form token but not an agent
    assert anon.post(f"/tickets/{t.number}/kb-draft", data={"csrf": mine},
                     follow_redirects=False).status_code in (303, 401, 403)
