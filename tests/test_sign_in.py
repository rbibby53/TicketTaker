"""Sign-in through the provider: the whole flow against a pretend one, the daily re-check, the provider's
back-channel logout, and signing out."""
import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response
from itsdangerous import TimestampSigner
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey
from sqlalchemy import select

from tests.conftest import csrf_of, login, submit_public

ISSUER = "https://auth.test/application/o/tickettaker/"
LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"

# The sign-in library talks to the provider with httpx2 when it is installed (it is: the Anthropic SDK needs it)
# and with httpx otherwise. respx only knows httpx, so the pretend provider is put one layer down, at the
# connection pool: httpcore2 under httpx2, httpcore under httpx.
try:
    import httpcore2  # noqa: F401
    from respx.mocks import HTTPCoreMocker

    class HTTPCore2Mocker(HTTPCoreMocker):  # registers itself with respx under its name
        name = "httpcore2"
        targets = [t.replace("httpcore.", "httpcore2.", 1) for t in HTTPCoreMocker.targets]

    _LAYER = "httpcore2"
except ImportError:
    _LAYER = "httpcore"
provider_net = respx.mock(using=_LAYER, assert_all_called=False)


class Provider:
    """The provider's side: its signing key, and the tokens it would send."""
    client_id = "tickettaker"

    def __init__(self):
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1"})

    async def load_server_metadata(self):
        return {"issuer": ISSUER, "id_token_signing_alg_values_supported": ["RS256"]}

    async def fetch_jwk_set(self, force=False):
        return {"keys": [self.key.as_dict(private=False)]}

    def token(self, key=None, alg="RS256", **changes):
        claims = {"iss": ISSUER, "aud": self.client_id, "iat": int(time.time()), "jti": "j1", "sub": "abc",
                  "sid": "s1", "events": {LOGOUT_EVENT: {}}}
        claims.update(changes)
        return jwt.encode({"alg": alg, "kid": "k1"}, {k: v for k, v in claims.items() if v is not None},
                          key or self.key)


@pytest.fixture()
def provider(client, monkeypatch):
    """Logout tokens are checked against this provider's keys (sign-in itself stays on the dev picker)."""
    from app import auth
    from app.config import get_settings
    p = Provider()
    monkeypatch.setattr(get_settings(), "oidc_issuer", ISSUER)
    monkeypatch.setattr(get_settings(), "oidc_client_id", p.client_id)
    monkeypatch.setattr(auth, "_client", lambda: p)
    return p


def give_sub(dbs, name, sub):
    from app.models import Person
    p = dbs.scalar(select(Person).where(Person.name == name))
    p.sub = sub
    dbs.commit()


def new_ticket(client):
    page = client.get("/tickets/new").text
    return client.post("/tickets/new", data={"csrf": csrf_of(page), "title": "Projector won't turn on",
                                             "description": "Dead since lunch.", "impact": "3", "urgency": "3"},
                       follow_redirects=False)


def test_daily_recheck_waits_for_a_page_load_and_leaves_the_public_side_alone(client, monkeypatch):
    from app import auth
    login(client)
    assert client.get("/desk", follow_redirects=False).status_code == 200
    form = client.get("/tickets/new").text
    start = time.time()
    monkeypatch.setattr(auth.time, "time", lambda: start + 25 * 3600)
    r = client.get("/tickets?state=open", follow_redirects=False)            # page load: back through sign-in
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/tickets%3Fstate%3Dopen"
    # saving something keeps working until the next page load, so a reply being typed is never lost...
    r = client.post("/tickets/new", data={"csrf": csrf_of(form), "title": "Projector won't turn on",
                                          "description": "Dead since lunch.", "impact": "3", "urgency": "3"},
                    follow_redirects=False)
    assert r.status_code == 303 and "/login" not in r.headers["location"]
    # ...and the public side never asks: the request form must not depend on the provider
    assert client.get("/", follow_redirects=False).status_code == 200
    assert client.get("/report", follow_redirects=False).status_code == 200
    # but only for as long again
    monkeypatch.setattr(auth.time, "time", lambda: start + 49 * 3600)
    r = client.post("/tickets/new", data={"csrf": csrf_of(form), "title": "x", "description": "y"},
                    headers={"Referer": "http://testserver/tickets/new"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/tickets/new"


def test_a_session_from_before_the_upgrade_is_rechecked_on_a_page_load(client):
    from app.config import get_settings
    login(client)
    form = client.get("/tickets/new").text
    # the same session as it was before sign-ins were timed: no auth_at
    signer = TimestampSigner(get_settings().secret_key)
    data = json.loads(base64.b64decode(signer.unsign(client.cookies.get("tt_session"))))
    del data["auth_at"]
    client.cookies.delete("tt_session")  # replace it: a second cookie of that name would leave the old one in use
    client.cookies.set("tt_session", signer.sign(base64.b64encode(json.dumps(data).encode())).decode())
    r = client.post("/tickets/new", data={"csrf": csrf_of(form), "title": "Projector won't turn on",
                                          "description": "Dead since lunch.", "impact": "3", "urgency": "3"},
                    follow_redirects=False)
    assert r.status_code == 303 and "/login" not in r.headers["location"]
    r = client.get("/desk", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/desk"


def test_backchannel_logout_ends_that_persons_sessions(client, dbs, provider):
    """Signing out of the provider (or being deactivated there) signs the person out here, and only them."""
    from app.models import Person
    login(client, "Ryan Agent")
    give_sub(dbs, "Ryan Agent", "abc")
    dbs.add(Person(name="Morgan", sub="other", email="m@example.test"))
    dbs.commit()

    r = client.post("/auth/backchannel-logout", data={"logout_token": provider.token(sub="other")})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert client.get("/desk", follow_redirects=False).status_code == 200    # someone else's logout: still in

    assert client.post("/auth/backchannel-logout", data={"logout_token": provider.token()}).status_code == 200
    r = client.get("/desk", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/desk"
    home = client.get("/")
    assert home.status_code == 200 and "Sign in" in home.text                # the public side still works


def test_backchannel_logout_refuses_bad_tokens(client, dbs, provider):
    login(client, "Ryan Agent")
    give_sub(dbs, "Ryan Agent", "abc")
    bad = [
        "",                                                             # nothing sent
        "not-a-token",
        provider.token(key=RSAKey.generate_key(2048)),                  # signed by someone else
        provider.token(key=OctKey.import_key("s" * 40), alg="HS256"),   # shared-secret signature
        provider.token(aud="another-app"),
        provider.token(iss="https://evil.test/"),
        provider.token(events={"something-else": {}}),
        provider.token(events=None),
        provider.token(nonce="n"),                                      # an ID token, replayed as a logout token
        provider.token(sub=None),
        provider.token(exp=1),
    ]
    for t in bad:
        assert client.post("/auth/backchannel-logout", data={"logout_token": t}).status_code == 400, t
    assert client.get("/desk", follow_redirects=False).status_code == 200    # and nobody was signed out


def test_signing_out_says_so(client):
    login(client)
    r = client.post("/logout", data={"csrf": csrf_of(client.get("/desk").text)})
    assert "signed out" in r.text and "Sign in" in r.text


def test_groups_claim_can_be_renamed_or_a_single_string(client, dbs, monkeypatch):
    from app import auth
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "oidc_admin_group", "TT Admins")
    monkeypatch.setattr(s, "oidc_groups_claim", "all_groups")
    p = auth.upsert_from_claims(dbs, {"sub": "z", "preferred_username": "zed", "groups": ["Staff"],
                                      "all_groups": ["Staff", "TT Admins"]})
    assert p.is_admin and p.is_agent and p.sso_groups == ["Staff", "TT Admins"]
    monkeypatch.setattr(s, "oidc_groups_claim", "groups")
    assert auth.upsert_from_claims(dbs, {"sub": "y", "preferred_username": "why", "groups": "TT Admins"}).is_admin


def test_next_is_kept_whole_and_local(anon):
    from app.auth import _safe_next
    r = anon.get("/tickets?state=open&mine=1", follow_redirects=False)
    assert r.headers["location"] == "/login?next=/tickets%3Fstate%3Dopen%26mine%3D1"
    assert _safe_next("/desk?x=1") == "/desk?x=1"
    for bad in ("//evil.test", "/\\evil.test", "https://evil.test", "/\t/evil.test", None):
        assert _safe_next(bad) == "/"


# ---------------------------------------------------------------- the real flow, against a pretend provider


@pytest.fixture()
def sso(app_env, monkeypatch):
    """The app as deployed: DEV_MODE off, a fresh OIDC client pointed at the pretend provider."""
    from authlib.integrations.starlette_client import OAuth
    for k, v in {"DEV_MODE": "false", "OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "tickettaker",
                 "OIDC_CLIENT_SECRET": "shh", "OIDC_AGENT_GROUP": "TT Agents", "OIDC_ADMIN_GROUP": "TT Admins",
                 "OIDC_ALLOWED_GROUP": "Staff"}.items():
        monkeypatch.setenv(k, v)
    from app import auth, config
    config.get_settings.cache_clear()
    monkeypatch.setattr(auth, "oauth", OAuth())
    monkeypatch.setattr(auth, "_registered", False)
    from app.main import create_app
    with TestClient(create_app()) as c:
        yield c


def pretend_provider(provider, claims):
    provider_net.get(ISSUER + ".well-known/openid-configuration").mock(return_value=Response(200, json={
        "issuer": ISSUER, "authorization_endpoint": ISSUER + "authorize", "token_endpoint": ISSUER + "token",
        "userinfo_endpoint": ISSUER + "userinfo", "jwks_uri": ISSUER + "jwks",
        "end_session_endpoint": ISSUER + "end-session/", "id_token_signing_alg_values_supported": ["RS256"]}))
    provider_net.get(ISSUER + "jwks").mock(return_value=Response(200, json={"keys": [provider.key.as_dict(private=False)]}))
    provider_net.get(ISSUER + "userinfo").mock(return_value=Response(200, json={"sub": claims["sub"]}))
    state = {}

    def token(request):
        assert parse_qs(request.content.decode())["code_verifier"]                # PKCE
        idt = provider.token(events=None, jti=None, nonce=state["nonce"], exp=int(time.time()) + 300, **claims)
        return Response(200, json={"access_token": "at", "token_type": "Bearer", "id_token": idt})

    provider_net.post(ISSUER + "token").mock(side_effect=token)
    return state


def start_sign_in(c, state, nxt=None):
    r = c.get("/login" + (f"?next={nxt}" if nxt else ""), follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith(ISSUER + "authorize")
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"] == ["http://testserver/auth/callback"]
    state["nonce"] = q["nonce"][0]
    return q["state"][0]


@provider_net
def test_sign_in_through_the_provider(sso):
    c, p = sso, Provider()
    assert submit_public(c, email="ryan@example.test").status_code == 303     # used the public form first
    state = pretend_provider(p, {"sub": "abc", "preferred_username": "rb", "name": "Ryan B",
                                 "email": "Ryan@example.test", "groups": ["Staff", "TT Agents"]})
    st = start_sign_in(c, state)
    r = c.get(f"/auth/callback?code=c1&state={st}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/desk"          # agents land on the desk
    assert c.get("/desk").status_code == 200 and c.get("/admin").status_code == 403
    assert "Printer is offline" in c.get("/my").text                           # and keep their earlier tickets

    # the provider says they signed out: signed out here too
    assert c.post("/auth/backchannel-logout", data={"logout_token": p.token()}).status_code == 200
    r = c.get("/desk", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/desk"

    # signing in again goes back to where they were headed; signing out goes to the provider's end-session
    st = start_sign_in(c, state, "/tickets")
    assert c.get(f"/auth/callback?code=c2&state={st}", follow_redirects=False).headers["location"] == "/tickets"
    r = c.post("/logout", data={"csrf": csrf_of(c.get("/desk").text)}, follow_redirects=False)
    assert r.headers["location"].startswith(ISSUER + "end-session/?client_id=tickettaker&post_logout_redirect_uri=")
    assert "signed out" in c.get("/").text


@provider_net
def test_sign_in_refusals(sso):
    c, p = sso, Provider()
    state = pretend_provider(p, {"sub": "nope", "preferred_username": "stranger", "groups": ["Elsewhere"]})
    st = start_sign_in(c, state)
    r = c.get(f"/auth/callback?code=c1&state={st}", follow_redirects=False)
    assert r.status_code == 403 and "without signing in" in r.text            # not in the allowed group
    assert c.get("/desk", follow_redirects=False).status_code == 303          # and not signed in

    start_sign_in(c, state, "/desk")
    r = c.get("/auth/callback?code=c1&state=made-up")                         # a stale or forged answer
    assert r.status_code == 400 and 'href="/login?next=/desk"' in r.text and "Try again" in r.text
    r = c.get("/auth/callback?error=access_denied&error_description=nope&state=x")
    assert r.status_code == 400 and "cancelled" in r.text
    r = c.get("/auth/callback", follow_redirects=False)                       # opened by hand: start over
    assert r.status_code == 303 and r.headers["location"] == "/login"


@provider_net
def test_sign_in_when_the_provider_is_down(sso):
    provider_net.get(ISSUER + ".well-known/openid-configuration").mock(return_value=Response(503))
    r = sso.get("/login?next=/desk")
    assert r.status_code == 502 and "answering right now" in r.text and 'href="/login?next=/desk"' in r.text
