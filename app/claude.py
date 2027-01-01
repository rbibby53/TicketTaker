"""Claude (the Anthropic API) as the first choice for the AI features, with the local model as the fallback.

Set ANTHROPIC_API_KEY to turn it on. Every structured question (triage, the assistant's answers and drafts,
Ask Rocky) then goes to Claude first; if Claude can't answer (no network, an API error, a spent budget, a
declined request) the caller falls back to the local Ollama model when OLLAMA_URL is set, so the features keep
working during an outage. After a failure Claude is skipped for a few minutes instead of making every ticket
wait for a time-out.

ANTHROPIC_BASE_URL can point at a gateway that holds the real key and enforces a budget; the key set here is
then only that gateway's token for this app.

Unlike the local model, this sends the prompt (ticket text, check results) to Anthropic. The safety rules are
unchanged: the reply must fit the same JSON schema and is validated again by the caller.
"""

import json
import logging
import threading
import time

import anthropic

from .config import get_settings

log = logging.getLogger(__name__)

MAX_TOKENS = 16000
SKIP_SHORT = 5 * 60  # network trouble, overload, rate limit, server errors
SKIP_LONG = 30 * 60  # the key is refused or the budget is spent: retrying soon can't help
# JSON-schema keywords the API's structured outputs don't accept. Callers cut text to length themselves.
_UNSUPPORTED = ("maxLength", "minLength", "maxItems", "minItems", "minimum", "maximum", "multipleOf")


class Unavailable(Exception):
    """Claude couldn't answer this time; the caller may use the local model."""


_lock = threading.Lock()
_state = {"skip_until": 0.0, "last_ok": None, "last_error": "", "last_error_at": None, "calls": 0, "failures": 0}


def configured() -> bool:
    return bool(get_settings().anthropic_api_key)


def usable() -> bool:
    """Configured and not in a pause after a failure."""
    return configured() and time.monotonic() >= _state["skip_until"]


def model(deep: bool = False) -> str:
    """The model for everyday questions, or (deep) the one for first looks at check tickets."""
    s = get_settings()
    return (s.claude_deep_model or s.claude_model) if deep else s.claude_model


def status() -> dict:
    """For the admin page. Makes no request."""
    s = get_settings()
    left = max(0, int(_state["skip_until"] - time.monotonic()))
    return {"configured": configured(), "model": s.claude_model, "base_url": s.anthropic_base_url,
            "paused_seconds": left, "last_ok": _state["last_ok"], "last_error": _state["last_error"],
            "last_error_at": _state["last_error_at"], "calls": _state["calls"], "failures": _state["failures"]}


def reset() -> None:
    """Forget the pause and the counters (tests, and the admin page's "try again")."""
    with _lock:
        _state.update(skip_until=0.0, last_ok=None, last_error="", last_error_at=None, calls=0, failures=0)


def strict_schema(fmt: dict) -> dict:
    """The app's schemas, in the form structured outputs accept: every object closed, no length limits."""
    if isinstance(fmt, list):
        return [strict_schema(x) for x in fmt]
    if not isinstance(fmt, dict):
        return fmt
    out = {k: strict_schema(v) for k, v in fmt.items() if k not in _UNSUPPORTED}
    if out.get("type") == "object":
        out["additionalProperties"] = False
    return out


def _fail(msg: str, pause: int) -> Unavailable:
    from .models import utcnow

    with _lock:
        _state["failures"] += 1
        _state["last_error"], _state["last_error_at"] = msg[:300], utcnow()
        if pause:
            _state["skip_until"] = time.monotonic() + pause
    return Unavailable(msg)


def _client() -> anthropic.Anthropic:
    s = get_settings()
    return anthropic.Anthropic(api_key=s.anthropic_api_key, base_url=s.anthropic_base_url or None,
                               timeout=float(s.claude_timeout), max_retries=1)


def chat(system: str, user: str, fmt: dict, deep: bool = False) -> tuple[dict, int]:
    """One structured question. Returns (reply object, milliseconds) or raises Unavailable."""
    from .models import utcnow

    s = get_settings()
    if not configured():
        raise Unavailable("ANTHROPIC_API_KEY is not set.")
    output_config: dict = {"format": {"type": "json_schema", "schema": strict_schema(fmt)}}
    if s.claude_effort:
        output_config["effort"] = s.claude_effort
    with _lock:
        _state["calls"] += 1
    t0 = time.monotonic()
    try:
        resp = _client().messages.create(model=model(deep), max_tokens=MAX_TOKENS, system=system,
                                         messages=[{"role": "user", "content": user}],
                                         output_config=output_config)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise _fail(f"Claude refused the key ({e.status_code}).", SKIP_LONG) from e
    except anthropic.PaymentRequiredError as e:  # 402: no credit left, or the gateway's budget is spent
        raise _fail(f"Claude's budget is spent: {e.message}", SKIP_LONG) from e
    except anthropic.BadRequestError as e:  # our request is wrong: pausing wouldn't fix it, so don't hide it
        raise _fail(f"Claude rejected the request: {e.message}", 0) from e
    except anthropic.RateLimitError as e:
        raise _fail("Claude is rate limited.", SKIP_SHORT) from e
    except anthropic.APIStatusError as e:
        raise _fail(f"Claude answered {e.status_code}.", SKIP_SHORT) from e
    except anthropic.APIConnectionError as e:  # includes time-outs
        raise _fail(f"Can't reach Claude: {e}", SKIP_SHORT) from e
    ms = int((time.monotonic() - t0) * 1000)
    if resp.stop_reason == "refusal":
        raise _fail("Claude declined this request.", 0)
    if resp.stop_reason == "max_tokens":
        raise _fail("Claude's reply was cut off.", 0)
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        raw = json.loads(text)
    except ValueError as e:
        raise _fail(f"Claude's reply wasn't valid JSON: {e}", 0) from e
    if not isinstance(raw, dict):
        raise _fail("Claude's reply wasn't an object.", 0)
    with _lock:
        _state["last_ok"] = utcnow()
    return raw, ms
