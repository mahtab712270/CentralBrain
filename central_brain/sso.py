"""Optional OIDC single sign-on for the web UI (Wave B 4.6.0).

OFF by default. Enabled only when ``CENTRALBRAIN_SSO=on`` *and* the issuer, client id,
client secret, redirect URI and a session secret (32+ chars) are all set. Otherwise
the ``/sso/*`` routes return 404 and the login page shows only the token form.

Policy:
- Authorization code flow with PKCE (S256), ``state`` and ``nonce``.
- The ID token is verified with the issuer's JWKS (RS*/ES*/PS*), ``iss``, ``aud``,
  ``exp``/``iat``, ``nonce``; ``email_verified`` must be true.
- The verified email must match an existing, active, non-service user. No account
  is created and no token is issued or rotated; the session is a separate signed
  cookie (HMAC-SHA256), 12 h by default. Optional email domain allowlist.
- Bearer tokens keep working for API and MCP exactly as before.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlencode

SESSION_COOKIE = "cb_sso_session"
TX_COOKIE = "cb_sso_tx"
TX_TTL = 600
_ALGS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"]


@dataclass(frozen=True)
class SsoConfig:
    issuer: str
    client_id: str
    client_secret: str
    redirect_uri: str
    session_secret: str
    allowed_domains: tuple[str, ...]
    label: str
    session_hours: int
    scopes: str


def flag_on() -> bool:
    return os.environ.get("CENTRALBRAIN_SSO", "off").strip().lower() in ("on", "1", "true", "yes")


def config_problems() -> list[str]:
    """Names of missing settings (never their values)."""
    need = {
        "CENTRALBRAIN_SSO_ISSUER": "issuer",
        "CENTRALBRAIN_SSO_CLIENT_ID": "client id",
        "CENTRALBRAIN_SSO_CLIENT_SECRET": "client secret",
        "CENTRALBRAIN_SSO_REDIRECT_URI": "redirect URI",
    }
    out = [label for key, label in need.items() if not os.environ.get(key, "").strip()]
    if len(os.environ.get("CENTRALBRAIN_SSO_SESSION_SECRET", "")) < 32:
        out.append("session secret (32+ chars)")
    issuer = os.environ.get("CENTRALBRAIN_SSO_ISSUER", "").strip()
    if issuer and not issuer.startswith("https://") and not os.environ.get("CENTRALBRAIN_SSO_ALLOW_HTTP"):
        out.append("issuer must be https")
    return out


def load_config() -> SsoConfig | None:
    if not flag_on() or config_problems():
        return None
    env = os.environ
    try:
        hours = max(1, min(int(env.get("CENTRALBRAIN_SSO_SESSION_HOURS", "12")), 72))
    except ValueError:
        hours = 12
    return SsoConfig(
        issuer=env["CENTRALBRAIN_SSO_ISSUER"].strip().rstrip("/"),
        client_id=env["CENTRALBRAIN_SSO_CLIENT_ID"].strip(),
        client_secret=env["CENTRALBRAIN_SSO_CLIENT_SECRET"].strip(),
        redirect_uri=env["CENTRALBRAIN_SSO_REDIRECT_URI"].strip(),
        session_secret=env["CENTRALBRAIN_SSO_SESSION_SECRET"],
        allowed_domains=tuple(
            d.strip().lower().lstrip("@") for d in env.get("CENTRALBRAIN_SSO_ALLOWED_DOMAINS", "").split(",") if d.strip()
        ),
        label=env.get("CENTRALBRAIN_SSO_LABEL", "Sign in with SSO").strip() or "Sign in with SSO",
        session_hours=hours,
        scopes="openid email profile",
    )


def status() -> dict[str, Any]:
    """Safe to show admins: on/off and which settings are missing, no values."""
    if not flag_on():
        return {"enabled": False, "state": "off"}
    probs = config_problems()
    return {"enabled": not probs, "state": "misconfigured" if probs else "on", "missing": probs}


# ---------------------------------------------------------------- signing

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict[str, Any], secret: str, purpose: str) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    mac = hmac.new(secret.encode(), f"{purpose}.{body}".encode(), hashlib.sha256).digest()
    return f"{body}.{_b64(mac)}"


def unsign(value: str, secret: str, purpose: str) -> dict[str, Any] | None:
    try:
        body, mac = value.split(".", 1)
        want = hmac.new(secret.encode(), f"{purpose}.{body}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(want, _unb64(mac)):
            return None
        data = json.loads(_unb64(body))
        if not isinstance(data, dict) or int(data.get("exp", 0)) < int(time.time()):
            return None
        return data
    except Exception:
        return None


def session_user_id(cookie: str | None) -> int | None:
    cfg = load_config()
    if cfg is None or not cookie:
        return None
    data = unsign(cookie, cfg.session_secret, "session")
    try:
        return int(data["uid"]) if data else None
    except (KeyError, TypeError, ValueError):
        return None


def make_session(cfg: SsoConfig, user_id: int) -> str:
    now = int(time.time())
    return sign({"uid": user_id, "iat": now, "exp": now + cfg.session_hours * 3600}, cfg.session_secret, "session")


# ---------------------------------------------------------------- IdP I/O (patched in tests)

def _http_get_json(url: str) -> dict[str, Any]:
    import httpx

    r = httpx.get(url, timeout=10.0, follow_redirects=False)
    r.raise_for_status()
    return dict(r.json())


def _http_post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    import httpx

    r = httpx.post(url, data=data, timeout=10.0, headers={"Accept": "application/json"})
    if r.status_code >= 400:
        raise SsoError("token exchange failed")
    return dict(r.json())


_DISCOVERY: dict[str, tuple[float, dict[str, Any]]] = {}


def discovery(cfg: SsoConfig) -> dict[str, Any]:
    hit = _DISCOVERY.get(cfg.issuer)
    if hit and hit[0] > time.time():
        return hit[1]
    doc = _http_get_json(cfg.issuer + "/.well-known/openid-configuration")
    if str(doc.get("issuer", "")).rstrip("/") != cfg.issuer:
        raise SsoError("issuer mismatch in discovery")
    _DISCOVERY[cfg.issuer] = (time.time() + 3600, doc)
    return doc


def reset_caches() -> None:
    _DISCOVERY.clear()


class SsoError(Exception):
    """Login refused; the message is safe to show (no secrets, no claims)."""


def _signing_key(jwks_uri: str, token: str) -> Any:
    import jwt

    return jwt.PyJWKClient(jwks_uri, cache_keys=True).get_signing_key_from_jwt(token).key


KeyResolver = Callable[[str, str], Any]


# ---------------------------------------------------------------- flow

def begin(cfg: SsoConfig) -> tuple[str, str]:
    """Return (authorization URL, signed transaction cookie)."""
    doc = discovery(cfg)
    state, nonce, verifier = (secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48))
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    params = {
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": cfg.redirect_uri,
        "scope": cfg.scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    tx = sign({"state": state, "nonce": nonce, "v": verifier, "exp": int(time.time()) + TX_TTL}, cfg.session_secret, "tx")
    return f"{doc['authorization_endpoint']}?{urlencode(params)}", tx


def finish(cfg: SsoConfig, *, code: str, state: str, tx_cookie: str | None,
           key_resolver: KeyResolver | None = None) -> dict[str, Any]:
    """Validate the callback and return verified ID-token claims."""
    import jwt

    tx = unsign(tx_cookie or "", cfg.session_secret, "tx")
    if not tx or not state or not hmac.compare_digest(str(tx.get("state", "")), state):
        raise SsoError("Sign-in expired or was tampered with. Try again.")
    if not code:
        raise SsoError("The identity provider returned no code.")
    doc = discovery(cfg)
    tok = _http_post_form(doc["token_endpoint"], {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": cfg.redirect_uri,
        "client_id": cfg.client_id,
        "client_secret": cfg.client_secret,
        "code_verifier": str(tx["v"]),
    })
    id_token = str(tok.get("id_token") or "")
    if not id_token:
        raise SsoError("The identity provider returned no ID token.")
    resolve = key_resolver or _signing_key
    try:
        key = resolve(str(doc["jwks_uri"]), id_token)
        claims = jwt.decode(
            id_token, key, algorithms=_ALGS, audience=cfg.client_id, issuer=cfg.issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]}, leeway=60,
        )
    except Exception as exc:
        raise SsoError("The ID token could not be verified.") from exc
    if not hmac.compare_digest(str(claims.get("nonce", "")), str(tx["nonce"])):
        raise SsoError("The ID token could not be verified.")
    azp = claims.get("azp")
    if isinstance(claims.get("aud"), list) and len(claims["aud"]) > 1 and azp != cfg.client_id:
        raise SsoError("The ID token could not be verified.")
    if claims.get("email_verified") is not True:
        raise SsoError("Your identity provider has not verified this email address.")
    email = str(claims.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise SsoError("The identity provider did not send an email address.")
    if cfg.allowed_domains and email.rsplit("@", 1)[1] not in cfg.allowed_domains:
        raise SsoError("This email domain is not allowed to sign in.")
    return claims
