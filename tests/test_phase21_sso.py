"""Wave B 4.6.0: optional OIDC SSO (off by default, strict ID-token checks, no account creation)."""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from central_brain import rbac, sso
from central_brain.server import create_app
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

ISS = "https://idp.example.test"
CID = "centralbrain-test"
SECRET = "s" * 40
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    for k in ("CENTRALBRAIN_SSO", "CENTRALBRAIN_SSO_ISSUER", "CENTRALBRAIN_SSO_CLIENT_ID",
              "CENTRALBRAIN_SSO_CLIENT_SECRET", "CENTRALBRAIN_SSO_REDIRECT_URI",
              "CENTRALBRAIN_SSO_SESSION_SECRET", "CENTRALBRAIN_SSO_ALLOWED_DOMAINS"):
        monkeypatch.delenv(k, raising=False)
    from central_brain.runtime.backend import configure_runtime_store

    configure_runtime_store("")
    sso.reset_caches()
    yield
    sso.reset_caches()
    rbac.reset_denial_cache()
    rbac.set_bot_guard(None)


def _enable(monkeypatch, **extra):
    env = {"CENTRALBRAIN_SSO": "on", "CENTRALBRAIN_SSO_ISSUER": ISS, "CENTRALBRAIN_SSO_CLIENT_ID": CID,
           "CENTRALBRAIN_SSO_CLIENT_SECRET": "idp-client-secret",
           "CENTRALBRAIN_SSO_REDIRECT_URI": "http://testserver/sso/callback",
           "CENTRALBRAIN_SSO_SESSION_SECRET": SECRET, **extra}
    for k, v in env.items():
        monkeypatch.setenv(k, v)


class FakeIdP:
    def __init__(self, monkeypatch):
        self.claims: dict = {}
        self.key = KEY
        self.posts: list[dict] = []
        monkeypatch.setattr(sso, "_http_get_json", self.get)
        monkeypatch.setattr(sso, "_http_post_form", self.post)
        monkeypatch.setattr(sso, "_signing_key", lambda uri, tok: KEY.public_key())

    def get(self, url):
        assert url == ISS + "/.well-known/openid-configuration"
        return {"issuer": ISS, "authorization_endpoint": ISS + "/authorize",
                "token_endpoint": ISS + "/token", "jwks_uri": ISS + "/jwks"}

    def post(self, url, data):
        self.posts.append(data)
        now = int(time.time())
        base = {"iss": ISS, "aud": CID, "sub": "abc", "iat": now, "exp": now + 300,
                "nonce": self.nonce, "email": "sso.user@corp.test", "email_verified": True}
        base.update(self.claims)
        base = {k: v for k, v in base.items() if v is not None}
        return {"id_token": jwt.encode(base, self.key, algorithm="RS256")}


def _start(c, idp):
    r = c.get("/sso/login", follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["client_id"] == [CID]
    idp.nonce = q["nonce"][0]
    return q["state"][0]


@pytest.fixture()
def people(db):
    u, tok = db.create_user("sso-user", role="user", email="SSO.User@corp.test")
    db.create_user("sso-bot", role="service", email="bot@corp.test")
    return {"user": u, "tok": tok}


def test_off_by_default(db, people):
    assert sso.status() == {"enabled": False, "state": "off"} and sso.load_config() is None
    with TestClient(create_app(db=db)) as c:
        assert c.get("/sso/login", follow_redirects=False).status_code == 404
        assert c.get("/sso/callback?code=x&state=y", follow_redirects=False).status_code == 404
        assert "/sso/login" not in c.get("/login").text
        # a forged session cookie is ignored while SSO is off
        c.cookies.set(sso.SESSION_COOKIE, sso.sign({"uid": people["user"].id, "exp": 2**31}, SECRET, "session"))
        assert c.get("/api/notifications").status_code == 401


def test_flag_on_but_incomplete_stays_off(db, monkeypatch, admin_token):
    monkeypatch.setenv("CENTRALBRAIN_SSO", "on")
    monkeypatch.setenv("CENTRALBRAIN_SSO_ISSUER", ISS)
    st = sso.status()
    assert st["state"] == "misconfigured" and not st["enabled"] and "client secret" in st["missing"]
    assert ISS not in repr(st)
    with TestClient(create_app(db=db)) as c:
        assert c.get("/sso/login", follow_redirects=False).status_code == 404
        h = {"Authorization": f"Bearer {admin_token}"}
        assert c.get("/api/sso/status", headers=h).json()["state"] == "misconfigured"


def test_happy_path_and_session(db, people, monkeypatch):
    _enable(monkeypatch)
    idp = FakeIdP(monkeypatch)
    with TestClient(create_app(db=db)) as c:
        assert "/sso/login" in c.get("/login").text
        state = _start(c, idp)
        r = c.get(f"/sso/callback?code=abc&state={state}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/memories"
        assert idp.posts[0]["code_verifier"] and idp.posts[0]["client_secret"] == "idp-client-secret"
        me = c.get("/api/notifications")
        assert me.status_code == 200
        # the bearer token was neither rotated nor placed in a cookie
        assert db.get_user_by_token(people["tok"]).id == people["user"].id
        assert people["tok"] not in "".join(c.cookies.values())
        # logout clears the SSO session
        c.get("/logout", follow_redirects=False)
        c.cookies.delete(sso.SESSION_COOKIE)
        assert c.get("/api/notifications").status_code == 401
    with db.connect() as conn:
        acts = [r["action"] for r in conn.execute("SELECT action FROM audit_log WHERE action LIKE 'sso.%'").fetchall()]
    assert "sso.login" in acts


@pytest.mark.parametrize("claims,why", [
    ({"aud": "someone-else"}, "verified"),
    ({"iss": "https://evil.test"}, "verified"),
    ({"exp": 1000, "iat": 900}, "verified"),
    ({"nonce": "wrong"}, "verified"),
    ({"email_verified": False}, "not verified"),
    ({"email_verified": None}, "not verified"),
    ({"email": "nobody@corp.test"}, "No active"),
    ({"email": "bot@corp.test"}, "No active"),
])
def test_rejections(db, people, monkeypatch, claims, why):
    _enable(monkeypatch)
    idp = FakeIdP(monkeypatch)
    idp.claims = claims
    with TestClient(create_app(db=db)) as c:
        state = _start(c, idp)
        r = c.get(f"/sso/callback?code=abc&state={state}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login?error=")
        assert why.split()[0] in parse_qs(urlparse(r.headers["location"]).query)["error"][0]
        assert sso.SESSION_COOKIE not in c.cookies
        assert c.get("/api/notifications").status_code == 401


def test_bad_signature_state_domain_and_tamper(db, people, monkeypatch):
    _enable(monkeypatch)
    idp = FakeIdP(monkeypatch)
    idp.key = OTHER
    with TestClient(create_app(db=db)) as c:
        state = _start(c, idp)
        assert "error=" in c.get(f"/sso/callback?code=abc&state={state}", follow_redirects=False).headers["location"]
        idp.key = KEY
        _start(c, idp)
        assert "error=" in c.get("/sso/callback?code=abc&state=forged", follow_redirects=False).headers["location"]
        # tampered session cookie
        good = sso.sign({"uid": people["user"].id, "exp": int(time.time()) + 60}, SECRET, "session")
        c.cookies.set(sso.SESSION_COOKIE, good[:-2] + "xx")
        assert c.get("/api/notifications").status_code == 401
        c.cookies.set(sso.SESSION_COOKIE, sso.sign({"uid": people["user"].id, "exp": int(time.time()) - 1}, SECRET, "session"))
        assert c.get("/api/notifications").status_code == 401
    monkeypatch.setenv("CENTRALBRAIN_SSO_ALLOWED_DOMAINS", "other.test")
    with TestClient(create_app(db=db)) as c:
        state = _start(c, idp)
        loc = c.get(f"/sso/callback?code=abc&state={state}", follow_redirects=False).headers["location"]
        assert "domain" in parse_qs(urlparse(loc).query)["error"][0]


def test_disabled_user_session_rejected(db, people, monkeypatch, admin_token):
    _enable(monkeypatch)
    with TestClient(create_app(db=db)) as c:
        c.cookies.set(sso.SESSION_COOKIE, sso.sign({"uid": people["user"].id, "exp": int(time.time()) + 60}, SECRET, "session"))
        assert c.get("/api/notifications").status_code == 200
        db.set_user_status(people["user"].id, "disabled")
        assert c.get("/api/notifications").status_code == 401
        h = {"Authorization": f"Bearer {people['tok']}"}
        assert c.get("/api/sso/status", headers={"Authorization": f"Bearer {admin_token}"}).json()["state"] == "on"
        assert c.get("/api/sso/status", headers=h).status_code in (401, 403)
