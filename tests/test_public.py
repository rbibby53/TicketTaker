import re

from sqlalchemy import select

from app import guard, tickets
from app.models import Comment, OutboxMail, Ticket

from .conftest import csrf_of, form_guard, login, submit_public


def test_home_and_kb_render(anon):
    r = anon.get("/")
    assert r.status_code == 200
    assert "Report an issue" in r.text and "General request" in r.text
    assert anon.get("/kb").status_code == 200
    assert anon.get("/healthz").json() == {"ok": True}


def test_public_report_creates_ticket_and_emails(anon, dbs):
    r = submit_public(anon)
    assert r.status_code == 303 and r.headers["location"].startswith("/t/INC")
    page = anon.get(r.headers["location"])
    assert page.status_code == 200 and "Printer is offline" in page.text
    t = dbs.scalar(select(Ticket))
    assert t.source == "public" and t.priority == 4 and t.requester.email == "pat@example.com"
    assert t.group is not None and t.group.name == "Service Desk"
    mails = dbs.scalars(select(OutboxMail)).all()
    assert any(m.to_addr == "pat@example.com" and t.number in m.subject for m in mails)
    body = next(m.text for m in mails if m.to_addr == "pat@example.com")
    assert tickets.requester_link(t) in body


def test_requires_proof_of_work(anon, dbs):
    page = anon.get("/report").text
    data = {"csrf": csrf_of(page), "ft": re.search(r'name="ft" value="([^"]+)"', page).group(1), "pow": "",
            "name": "Bot", "email": "bot@example.com", "title": "x", "description": "y"}
    r = anon.post("/report", data=data)
    assert r.status_code == 400 and "spam check" in r.text
    assert dbs.scalar(select(Ticket)) is None


def test_pow_cannot_be_reused(anon, dbs):
    page = anon.get("/report").text
    g = form_guard(page)
    base = {"name": "A", "email": "a@example.com", "title": "one", "description": "d"}
    assert anon.post("/report", data={**g, **base}, follow_redirects=False).status_code == 303
    r = anon.post("/report", data={**g, **base, "title": "two"})
    assert r.status_code == 400
    assert len(dbs.scalars(select(Ticket)).all()) == 1


def test_honeypot_pretends_success(anon, dbs):
    page = anon.get("/report").text
    r = anon.post("/report", data={**form_guard(page), "website": "http://spam", "name": "S", "email": "s@example.com",
                                   "title": "Buy", "description": "now"})
    assert r.status_code == 200 and "Submitted" in r.text
    assert dbs.scalar(select(Ticket)) is None


def test_too_fast(anon, monkeypatch):
    monkeypatch.setattr(guard, "MIN_FILL_SECONDS", 30)
    r = submit_public(anon)
    assert r.status_code == 400


def test_rate_limit_per_ip(anon, dbs):
    for i in range(5):
        assert submit_public(anon, title=f"t{i}", email=f"p{i}@example.com").status_code == 303
    r = submit_public(anon, title="t6", email="p6@example.com")
    assert r.status_code == 429
    assert len(dbs.scalars(select(Ticket)).all()) == 5


def test_validation_errors_keep_values(anon):
    page = anon.get("/report").text
    r = anon.post("/report", data={**form_guard(page), "name": "Pat", "email": "not-an-email", "title": "Kept",
                                   "description": ""})
    assert r.status_code == 400
    assert 'value="Kept"' in r.text and "valid email" in r.text


def test_requester_link_and_privacy(client, anon, dbs, app_env):
    from fastapi.testclient import TestClient

    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    link = tickets.requester_link(t).replace("http://testserver", "")
    stranger = TestClient(client.app)
    assert stranger.get(f"/t/{t.number}").status_code == 404
    assert stranger.get(f"/t/{t.number}?k=wrong").status_code == 404
    r = stranger.get(link, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/t/{t.number}"
    assert stranger.get(f"/t/{t.number}").status_code == 200

    # agent adds a work note and a public comment; only the comment is visible to the requester
    login(client)
    page = client.get(f"/tickets/{t.number}").text
    c = csrf_of(page)
    client.post(f"/tickets/{t.number}/comment", data={"csrf": c, "visibility": "internal", "body": "SECRET-NOTE"})
    client.post(f"/tickets/{t.number}/comment", data={"csrf": c, "visibility": "public", "body": "Please restart it"},
                files={"files": ("log.txt", b"internal log", "text/plain")})
    view = stranger.get(f"/t/{t.number}").text
    assert "Please restart it" in view and "SECRET-NOTE" not in view
    dbs.expire_all()
    assert dbs.scalar(select(Ticket)).first_response_at is not None


def test_requester_comment_reopen_and_close(client, anon, dbs):
    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    page = anon.get(f"/t/{t.number}").text
    r = anon.post(f"/t/{t.number}/comment", data={"csrf": csrf_of(page), "body": "Also the scanner"},
                  follow_redirects=False)
    assert r.status_code == 303
    assert dbs.scalar(select(Comment).where(Comment.body == "Also the scanner")) is not None

    login(client)
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    r = client.post(f"/tickets/{t.number}/update", data={"csrf": c, "action": "resolve"}, follow_redirects=False)
    dbs.expire_all()
    assert dbs.get(Ticket, t.id).state != "resolved"  # notes required
    client.post(f"/tickets/{t.number}/update", data={"csrf": c, "action": "resolve", "resolution_code": "solved",
                                                      "resolution_notes": "Replaced the cable"})
    dbs.expire_all()
    assert dbs.get(Ticket, t.id).state == "resolved"

    page = anon.get(f"/t/{t.number}").text
    assert "Replaced the cable" in page
    anon.post(f"/t/{t.number}/comment", data={"csrf": csrf_of(page), "action": "reopen", "body": "Still broken"})
    dbs.expire_all()
    assert dbs.get(Ticket, t.id).state == "in_progress"


def test_find_my_tickets_does_not_reveal(anon, dbs):
    submit_public(anon)
    for email in ("pat@example.com", "nobody@example.com"):
        page = anon.get("/find").text
        r = anon.post("/find", data={**form_guard(page), "email": email})
        assert "Check your inbox" in r.text
    mails = dbs.scalars(select(OutboxMail).where(OutboxMail.subject.like("%tickets"))).all()
    assert [m.to_addr for m in mails] == ["pat@example.com"]


def test_public_form_can_be_turned_off(client, anon, dbs):
    from app import appsettings

    appsettings.put(dbs, "public_form", False)
    dbs.commit()
    assert anon.get("/report").status_code == 403


def test_replaced_link_ends_sessions_that_used_the_old_one(client, anon, dbs):
    from fastapi.testclient import TestClient

    submit_public(anon)
    t = dbs.scalar(select(Ticket))
    old = tickets.requester_link(t).replace("http://testserver", "")
    other = TestClient(client.app)  # someone the old link was forwarded to, who already opened it
    other.get(old)
    assert other.get(f"/t/{t.number}").status_code == 200 and anon.get(f"/t/{t.number}").status_code == 200

    login(client)
    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    assert client.post(f"/tickets/{t.number}/link", data={"csrf": c}, follow_redirects=False).status_code == 303
    dbs.expire_all()
    t = dbs.scalar(select(Ticket))
    # the old link is dead, and so is every browser session that got in with it
    assert other.get(old).status_code == 404
    assert other.get(f"/t/{t.number}").status_code == 404 and anon.get(f"/t/{t.number}").status_code == 404
    page = other.get("/find").text
    r = other.post(f"/t/{t.number}/comment", data={"csrf": csrf_of(page), "body": "still here"}, follow_redirects=False)
    assert r.status_code == 404
    assert dbs.scalar(select(Comment).where(Comment.body == "still here")) is None
    # the new link works
    assert other.get(tickets.requester_link(t).replace("http://testserver", ""), follow_redirects=False).status_code == 303
    assert other.get(f"/t/{t.number}").status_code == 200
