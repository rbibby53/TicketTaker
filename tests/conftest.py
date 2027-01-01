import base64
import hashlib
import json
import re

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEV_MODE", "true")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("BACKGROUND_JOBS", "false")
    monkeypatch.setenv("POW_MAX_NUMBER", "1000")
    monkeypatch.setenv("BASE_URL", "http://testserver")
    monkeypatch.setenv("SMTP_HOST", "")
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    from app import claude, config, db, guard

    config.get_settings.cache_clear()
    db.reset_engine()
    guard.reset()
    claude.reset()
    monkeypatch.setattr(guard, "MIN_FILL_SECONDS", 0)
    yield tmp_path
    db.reset_engine()
    config.get_settings.cache_clear()


@pytest.fixture()
def client(app_env):
    from app.main import create_app

    with TestClient(create_app()) as c:
        yield c


@pytest.fixture()
def anon(app_env, client):
    """A second, signed-out browser on the same app."""
    return TestClient(client.app)


@pytest.fixture()
def dbs(client):
    from app.db import SessionLocal

    s = SessionLocal()
    yield s
    s.close()


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf token on page"
    return m.group(1)


def form_guard(html: str) -> dict:
    """Solve the page's proof-of-work like the browser does."""
    ft = re.search(r'name="ft" value="([^"]+)"', html).group(1)
    raw = re.search(r'data-challenge="([^"]+)"', html).group(1)
    ch = json.loads(raw.replace("&#34;", '"').replace("&quot;", '"').replace("&amp;", "&"))
    for n in range(ch["maxnumber"] + 1):
        if hashlib.sha256(f"{ch['salt']}{n}".encode()).hexdigest() == ch["challenge"]:
            break
    payload = base64.b64encode(json.dumps({"algorithm": "SHA-256", "salt": ch["salt"], "number": n,
                                           "challenge": ch["challenge"], "signature": ch["signature"]}).encode())
    return {"ft": ft, "pow": payload.decode(), "csrf": csrf_of(html)}


def login(client, name="Ryan Agent", role="admin"):
    client.get("/login")
    r = client.post("/dev-login", data={"new_name": name, "role": role}, follow_redirects=False)
    assert r.status_code == 303


def submit_public(c, title="Printer is offline", description="It says offline since this morning.",
                  email="pat@example.com", name="Pat Doe", **extra):
    page = c.get("/report").text
    data = {**form_guard(page), "name": name, "email": email, "title": title, "description": description,
            "impact": "3", "urgency": "2", **extra}
    return c.post("/report", data=data, follow_redirects=False)
