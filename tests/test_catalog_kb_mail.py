import smtplib
from pathlib import Path

import pytest
from sqlalchemy import select

from app import mail, md
from app.catalog import clean_fields, collect
from app.models import KbArticle, OutboxMail, Ticket

from .conftest import csrf_of, form_guard, login


class FakeForm(dict):
    def getlist(self, k):
        v = self.get(k)
        return v if isinstance(v, list) else ([v] if v is not None else [])


def test_clean_fields_and_collect():
    fields = clean_fields([{"label": "Device", "type": "select", "options": "Phone\nLaptop", "required": True},
                           {"label": "Need by", "type": "date"}, {"label": "", "type": "text"}])
    assert [f["name"] for f in fields] == ["device", "need_by"]
    v, errors, _ = collect(fields, FakeForm({"v_device": "Toaster", "v_need_by": "soon"}))
    assert set(errors) == {"device", "need_by"}
    v, errors, _ = collect(fields, FakeForm({"v_device": "Laptop", "v_need_by": "2027-01-02"}))
    assert not errors and v == [{"label": "Device", "value": "Laptop"}, {"label": "Need by", "value": "2027-01-02"}]
    with pytest.raises(ValueError):
        clean_fields([{"label": "A", "type": "nope"}])


def test_catalog_request_public(anon, dbs):
    page = anon.get("/catalog/device-help").text
    data = {**form_guard(page), "name": "Lee", "email": "lee@example.com", "v_device": "Printer",
            "v_what_do_you_need_help_with": "Won't print double-sided", "urgency": "2"}
    r = anon.post("/catalog/device-help", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/t/REQ")
    t = dbs.scalar(select(Ticket))
    assert t.kind == "request" and t.catalog_item.slug == "device-help"
    assert {"label": "Device", "value": "Printer"} in t.variables
    assert "print double-sided" in anon.get(f"/t/{t.number}").text


def test_catalog_required_fields(anon, dbs):
    page = anon.get("/catalog/device-help").text
    r = anon.post("/catalog/device-help", data={**form_guard(page), "name": "Lee", "email": "lee@example.com"})
    assert r.status_code == 400 and "This is required" in r.text
    assert dbs.scalar(select(Ticket)) is None


def test_kb_visibility_and_suggest(client, anon, dbs):
    login(client)
    c = csrf_of(client.get("/kb/new").text)
    client.post("/kb/new", data={"csrf": c, "title": "Reset your Wi-Fi router", "body": "Unplug it for 30 s.",
                                 "state": "published", "visibility": "public", "category": "Network"})
    client.post("/kb/new", data={"csrf": c, "title": "Router admin password location", "body": "In the vault.",
                                 "state": "published", "visibility": "agents", "category": "Network"})
    client.post("/kb/new", data={"csrf": c, "title": "Router draft", "body": "wip", "state": "draft",
                                 "visibility": "public"})
    res = anon.get("/api/kb/suggest?q=router wifi").json()["results"]
    titles = [r["title"] for r in res]
    assert titles == ["Reset your Wi-Fi router"]
    agent_titles = [r["title"] for r in client.get("/api/kb/suggest?q=router").json()["results"]]
    assert "Router admin password location" in agent_titles
    secret = dbs.scalar(select(KbArticle).where(KbArticle.visibility == "agents"))
    assert anon.get(f"/kb/{secret.number}").status_code == 404
    assert "Reset your Wi-Fi router" in anon.get("/kb?q=wifi").text


def test_markdown_is_sanitized():
    out = str(md.render('<script>alert(1)</script> [x](javascript:alert(1)) **ok** https://example.com/a'))
    assert "<script" not in out and 'href="javascript' not in out
    assert "<strong>ok</strong>" in out and 'href="https://example.com/a"' in out


def test_outbox_sends_and_retries(client, dbs, monkeypatch):
    from app import config

    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    config.get_settings.cache_clear()
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def login(self, *a):
            pass

        def send_message(self, msg):
            sent.append(msg)

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    mail.queue(dbs, "x@example.com", "Hello", heading="Hi", lines=["Body"], button_url="https://e.test/t")
    dbs.commit()
    assert mail.send_due(dbs) == 1
    assert sent[0]["To"] == "x@example.com" and sent[0]["Auto-Submitted"] == "auto-generated"
    assert sent[0].get_body(("html",)) is not None

    def boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(smtplib, "SMTP_SSL", boom)
    m = mail.queue(dbs, "y@example.com", "Again", heading="Hi")
    dbs.commit()
    assert mail.send_due(dbs) == 0
    dbs.refresh(m)
    assert m.status == "queued" and m.attempts == 1 and "refused" in m.last_error


def test_invalid_addresses_are_not_queued(dbs):
    assert mail.queue(dbs, "bad\n@x.com", "s", heading="h") is None
    assert mail.queue(dbs, "no-at-sign", "s", heading="h") is None


def test_security_headers_and_no_inline_code(anon):
    r = anon.get("/")
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert r.headers["x-frame-options"] == "DENY"
    tpl = Path(__file__).resolve().parent.parent / "app" / "templates"
    for f in tpl.rglob("*.html"):
        if "email" in f.parts:
            continue
        text = f.read_text()
        assert 'style="' not in text, f"inline style in {f.name} (blocked by CSP)"
        assert "<script>" not in text and "javascript:" not in text, f.name
        assert " onclick=" not in text and " onchange=" not in text, f.name


def test_subject_is_one_line(dbs):
    # a line break in a ticket title must not reach the Subject header (the message would never send)
    m = mail.queue(dbs, "a@example.com", "[INC0001001] New incident: printer\r\nBcc: x@example.com", heading="h")
    assert m.subject == "[INC0001001] New incident: printer Bcc: x@example.com"
    assert mail._build(m)["Subject"] == m.subject
