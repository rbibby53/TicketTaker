"""Anti-spam for the public (no sign-in) forms.

Four layers, none needing a third-party service:
  1. honeypot field (bots fill every input; people never see it)
  2. form timer (a signed timestamp: posts faster than 3 s or older than 4 h are refused)
  3. proof of work (ALTCHA-style: the browser finds n with sha256(salt+n) == challenge, ~0.5 s)
  4. per-IP and per-email rate limits (in memory; the app runs as a single process)
"""

import hashlib
import hmac
import json
import secrets
import threading
import time
from base64 import b64decode
from collections import defaultdict, deque

from itsdangerous import BadSignature, SignatureExpired, TimestampSigner

from .config import get_settings

MIN_FILL_SECONDS = 3
MAX_FORM_AGE = 4 * 3600
HONEYPOT = "website"

_lock = threading.Lock()
_used: dict[str, float] = {}
_hits: dict[tuple[str, str], deque] = defaultdict(deque)


def _key() -> bytes:
    return hashlib.sha256(("tt-guard:" + get_settings().secret_key).encode()).digest()


# ------------------------------------------------------------------ form timer


def form_token() -> str:
    return TimestampSigner(_key(), salt="form-timer").sign(secrets.token_hex(8)).decode()


def check_form_token(tok: str | None) -> str | None:
    """None if fine, else a reason."""
    if not tok:
        return "missing form token"
    signer = TimestampSigner(_key(), salt="form-timer")
    try:
        _, ts = signer.unsign(tok, max_age=MAX_FORM_AGE, return_timestamp=True)
    except SignatureExpired:
        return "form expired"
    except BadSignature:
        return "bad form token"
    if time.time() - ts.timestamp() < MIN_FILL_SECONDS:
        return "too fast"
    return None


# ------------------------------------------------------------------ proof of work


def new_challenge() -> dict:
    s = get_settings()
    expires = int(time.time()) + MAX_FORM_AGE
    salt = f"{secrets.token_hex(12)}?expires={expires}"
    number = secrets.randbelow(max(1000, s.pow_max_number))
    challenge = hashlib.sha256(f"{salt}{number}".encode()).hexdigest()
    sig = hmac.new(_key(), challenge.encode(), hashlib.sha256).hexdigest()
    return {"algorithm": "SHA-256", "salt": salt, "challenge": challenge,
            "maxnumber": max(1000, s.pow_max_number), "signature": sig}


def check_pow(payload: str | None) -> str | None:
    if not payload:
        return "missing proof of work"
    try:
        data = json.loads(b64decode(payload, validate=False).decode())
        salt, number, challenge, sig = (str(data["salt"]), int(data["number"]), str(data["challenge"]),
                                        str(data["signature"]))
    except (ValueError, KeyError, TypeError):
        return "bad proof of work"
    good_sig = hmac.new(_key(), challenge.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good_sig, sig):
        return "bad signature"
    if hashlib.sha256(f"{salt}{number}".encode()).hexdigest() != challenge:
        return "wrong answer"
    try:
        expires = int(salt.rsplit("expires=", 1)[1])
    except (IndexError, ValueError):
        return "bad salt"
    now = time.time()
    if expires < now:
        return "challenge expired"
    with _lock:
        for k, exp in list(_used.items()):
            if exp < now:
                del _used[k]
        if challenge in _used:
            return "challenge reused"
        _used[challenge] = expires
    return None


# ------------------------------------------------------------------ rate limits


def hit(bucket: str, key: str, limits: list[tuple[int, int]]) -> bool:
    """Record a hit; False if any (max_hits, window_seconds) limit is already reached."""
    now = time.time()
    longest = max(w for _, w in limits)
    with _lock:
        q = _hits[(bucket, key)]
        while q and q[0] < now - longest:
            q.popleft()
        for max_hits, window in limits:
            if sum(1 for t in q if t >= now - window) >= max_hits:
                return False
        q.append(now)
        return True


def reset() -> None:
    """Tests only."""
    with _lock:
        _used.clear()
        _hits.clear()


def looks_spammy(*texts: str) -> bool:
    joined = " ".join(t or "" for t in texts).lower()
    return joined.count("http://") + joined.count("https://") > 8
