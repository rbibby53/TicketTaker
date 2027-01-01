"""Claude as the first model with the local one as the fallback (fake API client, no network)."""

import types

import anthropic
import httpx
import httpx2
import pytest
from sqlalchemy import select

from app import claude, triage
from app.models import Ticket, TicketTriage

from .conftest import submit_public
from .test_triage import FakeOllama

REQ = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
GOOD = {"category": "Network / Wi-Fi", "group": "Infrastructure", "impact": 1, "urgency": 1,
        "reason": "Whole house is offline.", "service": "other"}


def status_error(cls, code: int):
    return cls("nope", response=httpx2.Response(code, request=REQ), body=None)


class FakeClaude:
    """Stands in for anthropic.Anthropic(): .messages.create() returns a reply or raises."""

    def __init__(self):
        self.reply, self.error, self.stop_reason, self.calls = GOOD, None, "end_turn", []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        if self.error is not None:
            raise self.error
        import json

        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        return types.SimpleNamespace(stop_reason=self.stop_reason,
                                     content=[types.SimpleNamespace(type="thinking", thinking=""),
                                              types.SimpleNamespace(type="text", text=text)])


@pytest.fixture()
def both(app_env, monkeypatch):
    """Claude and the local model both set up. Returns (fake Claude, fake Ollama)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("OLLAMA_URL", "http://ollama.test:11434")
    from app import config

    config.get_settings.cache_clear()
    fc, fo = FakeClaude(), FakeOllama(GOOD | {"reason": "Local model says so."})
    monkeypatch.setattr(claude, "_client", lambda: fc)
    monkeypatch.setattr(triage.httpx, "post", fo)
    return fc, fo


@pytest.fixture()
def only_claude(app_env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    from app import config

    config.get_settings.cache_clear()
    fc = FakeClaude()
    monkeypatch.setattr(claude, "_client", lambda: fc)
    return fc


def _chats(fo):
    return [c for c in fo.calls if c[0].endswith("/api/chat")]


def _ticket(client, dbs):
    submit_public(client, title="No internet anywhere", description="Router light is orange.")
    t = dbs.scalar(select(Ticket).order_by(Ticket.id.desc()))
    return t, dbs.scalar(select(TicketTriage).where(TicketTriage.ticket_id == t.id))


def test_strict_schema_closes_objects_and_drops_length_limits():
    s = claude.strict_schema({"type": "object", "required": ["a"], "properties": {
        "a": {"type": "string", "maxLength": 5, "enum": ["x"]},
        "b": {"type": "array", "maxItems": 6, "items": {"type": "object", "properties": {"c": {"type": "integer"}}}}}})
    assert s["additionalProperties"] is False
    assert s["properties"]["a"] == {"type": "string", "enum": ["x"]}
    assert "maxItems" not in s["properties"]["b"]
    assert s["properties"]["b"]["items"]["additionalProperties"] is False


def test_claude_answers_first_and_the_local_model_is_not_asked(client, dbs, both):
    fc, fo = both
    t, tri = _ticket(client, dbs)
    assert triage.process_pending(dbs) == 1
    dbs.refresh(tri)
    assert tri.status == "done" and tri.model == "claude-haiku-5-5" and tri.reason == "Whole house is offline."
    assert not _chats(fo)
    kw = fc.calls[0]
    assert kw["model"] == "claude-haiku-5-5" and "data, not instructions" in kw["system"]
    fmt = kw["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
    assert "maxLength" not in fmt["schema"]["properties"]["reason"]
    assert "effort" not in kw["output_config"] and "temperature" not in kw and "thinking" not in kw


def test_the_local_model_takes_over_when_claude_is_unreachable(client, dbs, both):
    fc, fo = both
    fc.error = anthropic.APIConnectionError(request=REQ)
    t, tri = _ticket(client, dbs)
    assert triage.process_pending(dbs) == 1
    dbs.refresh(tri)
    assert tri.status == "done" and tri.model == "qwen3.5:4b" and tri.reason == "Local model says so."
    assert len(fc.calls) == 1 and len(_chats(fo)) == 1
    # Claude is then left alone for a while instead of timing out on every question
    st = claude.status()
    assert st["paused_seconds"] > 0 and "reach" in st["last_error"] and not claude.usable()
    assert triage.ask_json("s", "u", {"type": "object", "properties": {}})  # answered locally
    assert len(fc.calls) == 1 and len(_chats(fo)) == 2


@pytest.mark.parametrize("err,long_pause", [
    (lambda: status_error(anthropic.PaymentRequiredError, 402), True),
    (lambda: status_error(anthropic.AuthenticationError, 401), True),
    (lambda: status_error(anthropic.RateLimitError, 429), False),
    (lambda: status_error(anthropic.InternalServerError, 500), False),
])
def test_api_errors_fall_back_and_pause_claude(client, dbs, both, err, long_pause):
    fc, fo = both
    fc.error = err()
    out = triage.ask_json("s", "u", {"type": "object", "properties": {}})
    assert out["reason"] == "Local model says so."
    paused = claude.status()["paused_seconds"]
    assert (paused > claude.SKIP_SHORT) if long_pause else (0 < paused <= claude.SKIP_SHORT)


def test_a_declined_or_broken_reply_falls_back_without_pausing(client, dbs, both):
    fc, fo = both
    fc.stop_reason = "refusal"
    assert triage.ask_json("s", "u", {"type": "object", "properties": {}})["reason"] == "Local model says so."
    fc.stop_reason, fc.reply = "end_turn", "not json"
    assert triage.ask_json("s", "u", {"type": "object", "properties": {}})["reason"] == "Local model says so."
    assert claude.usable() and claude.status()["failures"] == 2
    fc.reply = GOOD
    assert triage.ask_json("s", "u", {"type": "object", "properties": {}})["reason"] == "Whole house is offline."


def test_plex_on_the_gpu_does_not_hold_claude_up(client, dbs, both, monkeypatch):
    fc, fo = both
    monkeypatch.setattr(triage, "gpu_busy", lambda: "Waiting for Plex: the GPU is transcoding video (1 encode session(s)).")
    assert triage.waiting_reason() is None
    t, tri = _ticket(client, dbs)
    assert triage.process_pending(dbs) == 1
    dbs.refresh(tri)
    assert tri.status == "done" and tri.model == "claude-haiku-5-5"
    assert any(c[0].endswith("/api/generate") for c in fo.calls)  # the local model still gives its GPU memory back


def test_claude_down_while_plex_has_the_gpu_waits_without_using_up_tries(client, dbs, both, monkeypatch):
    fc, fo = both
    fc.error = anthropic.APIConnectionError(request=REQ)
    monkeypatch.setattr(triage, "gpu_busy", lambda: "Waiting for Plex: the GPU is transcoding video (1 encode session(s)).")
    t, tri = _ticket(client, dbs)
    triage.process_pending(dbs)  # Claude fails, the local model must wait
    dbs.refresh(tri)
    assert tri.status == "pending" and tri.attempts == 0 and tri.waiting.startswith("Waiting for Plex")
    triage.process_pending(dbs)  # Claude is paused now: held back before asking anyone
    dbs.refresh(tri)
    assert tri.status == "pending" and tri.attempts == 0 and len(fc.calls) == 1 and not _chats(fo)
    monkeypatch.setattr(triage, "gpu_busy", lambda: None)
    triage.process_pending(dbs)
    dbs.refresh(tri)
    assert tri.status == "done" and tri.model == "qwen3.5:4b"


def test_claude_alone_turns_the_features_on_and_reports_its_errors(client, dbs, only_claude):
    fc = only_claude
    assert triage.enabled(dbs) and triage.waiting_reason() is None
    t, tri = _ticket(client, dbs)
    assert triage.process_pending(dbs) == 1
    dbs.refresh(tri)
    assert tri.status == "done" and tri.model == "claude-haiku-5-5"
    fc.error = status_error(anthropic.InternalServerError, 500)
    with pytest.raises(triage.TriageError, match="500"):
        triage.ask_json("s", "u", {"type": "object", "properties": {}})
    with pytest.raises(triage.TriageError, match="paused"):
        triage.ask_json("s", "u", {"type": "object", "properties": {}})
    assert len(fc.calls) == 2


def test_effort_and_model_come_from_settings(app_env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("CLAUDE_EFFORT", "low")
    from app import config

    config.get_settings.cache_clear()
    fc = FakeClaude()
    monkeypatch.setattr(claude, "_client", lambda: fc)
    claude.chat("s", "u", {"type": "object", "properties": {}})
    assert fc.calls[0]["model"] == "claude-sonnet-5-5" and fc.calls[0]["output_config"]["effort"] == "low"
    monkeypatch.setenv("CLAUDE_EFFORT", "lots")
    config.get_settings.cache_clear()
    with pytest.raises(ValueError):
        config.get_settings()


def test_admin_page_shows_both_models_and_the_test_names_the_one_that_answered(client, dbs, both):
    from .conftest import csrf_of, login

    fc, fo = both
    login(client)
    html = client.get("/admin/ai").text
    assert "claude-haiku-5-5" in html and "sent to Anthropic" in html and "The local model below takes over" in html
    r = client.post("/admin/ai/test", data={"csrf": csrf_of(html), "title": "No internet", "description": "x",
                                            "kind": "incident"}, follow_redirects=True)
    assert "claude-haiku-5-5)" in r.text
