"""Outgoing mail. Everything goes through the outbox table, and a background loop sends it with
retries, so a slow or failing SMTP server never blocks a page or loses a message."""

import logging
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import md
from .config import get_settings
from .models import OutboxMail, utcnow

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 8
_env = Environment(loader=FileSystemLoader(str(Path(__file__).parent / "templates" / "email")),
                   autoescape=select_autoescape(["html"]))
_env.filters["md"] = md.render


def valid_email(addr: str | None) -> bool:
    if not addr or len(addr) > 320 or "\n" in addr or "\r" in addr:
        return False
    name, email = parseaddr(addr)
    if not email or email != addr.strip() or email.count("@") != 1:
        return False
    local, domain = email.rsplit("@", 1)
    return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".") \
        and " " not in email


def queue(db: Session, to: str, subject: str, *, heading: str, lines: list[str] | None = None,
          quote: str | None = None, quote_by: str | None = None, facts: list[tuple[str, str]] | None = None,
          button_url: str | None = None, button_label: str | None = None, footer: str | None = None,
          ticket_id: int | None = None, sections: list[tuple[str, list[str]]] | None = None) -> OutboxMail | None:
    to = (to or "").strip().lower()
    if not valid_email(to):
        log.info("Not queuing mail to invalid address %r", to)
        return None
    subject = " ".join(subject.split())[:300]  # one line: a line break (e.g. in a ticket title) can't be a header
    s = get_settings()
    ctx = {"app_name": s.app_name, "base_url": s.base_url, "heading": heading, "lines": lines or [],
           "quote": quote, "quote_by": quote_by, "facts": facts or [], "button_url": button_url,
           "button_label": button_label or "Open", "footer": footer, "subject": subject,
           "sections": sections or []}
    m = OutboxMail(to_addr=to, subject=subject, text=_env.get_template("notice.txt").render(ctx),
                   html=_env.get_template("notice.html").render(ctx), ticket_id=ticket_id,
                   status="queued", next_try_at=utcnow())
    db.add(m)
    return m


def _build(m: OutboxMail) -> EmailMessage:
    s = get_settings()
    msg = EmailMessage()
    name, addr = parseaddr(s.mail_from)
    msg["From"] = formataddr((name or s.app_name, addr))
    msg["To"] = m.to_addr
    msg["Subject"] = m.subject
    msg["Message-ID"] = make_msgid(domain=addr.split("@")[-1] if "@" in addr else None)
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Auto-Response-Suppress"] = "All"
    msg.set_content(m.text)
    if m.html:
        msg.add_alternative(m.html, subtype="html")
    return msg


def _smtp():
    s = get_settings()
    ctx = ssl.create_default_context()
    if s.smtp_security == "ssl":
        conn = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=s.smtp_timeout, context=ctx)
    else:
        conn = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=s.smtp_timeout)
        if s.smtp_security == "starttls":
            conn.starttls(context=ctx)
    if s.smtp_username:
        conn.login(s.smtp_username, s.smtp_password)
    return conn


def send_due(db: Session, limit: int = 30) -> int:
    """Send queued mail whose time has come. Returns how many were sent."""
    s = get_settings()
    now = utcnow()
    rows = db.scalars(select(OutboxMail).where(OutboxMail.status == "queued", OutboxMail.next_try_at <= now)
                      .order_by(OutboxMail.id).limit(limit)).all()
    if not rows:
        return 0
    if not s.mail_enabled:
        for m in rows:
            m.status, m.last_error = "skipped", "SMTP_HOST not set"
            log.info("Mail not sent (no SMTP_HOST): %s → %s", m.subject, m.to_addr)
        db.commit()
        return 0
    sent = 0
    try:
        conn = _smtp()
    except Exception as e:  # server down / bad login: retry everything later
        for m in rows:
            _fail(m, e, now)
        db.commit()
        log.warning("SMTP connect failed: %s", e)
        return 0
    try:
        for m in rows:
            try:
                conn.send_message(_build(m))
                m.status, m.sent_at, m.last_error = "sent", utcnow(), ""
                m.attempts += 1
                sent += 1
            except smtplib.SMTPRecipientsRefused as e:
                m.attempts += 1
                m.status, m.last_error = "failed", f"recipient refused: {e}"[:2000]
            except Exception as e:
                _fail(m, e, now)
            db.commit()
    finally:
        try:
            conn.quit()
        except Exception:
            pass
    return sent


def _fail(m: OutboxMail, e: Exception, now) -> None:
    m.attempts += 1
    m.last_error = f"{type(e).__name__}: {e}"[:2000]
    if m.attempts >= MAX_ATTEMPTS:
        m.status = "failed"
    else:
        m.next_try_at = now + timedelta(minutes=2 ** m.attempts)


def test_connection() -> str | None:
    """None if SMTP login works, else the error."""
    if not get_settings().mail_enabled:
        return "SMTP_HOST is not set, so mail is recorded but never sent."
    try:
        conn = _smtp()
        conn.noop()
        conn.quit()
        return None
    except Exception as e:
        return f"{type(e).__name__}: {e}"
