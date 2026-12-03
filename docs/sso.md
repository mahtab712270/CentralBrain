# Optional OIDC single sign-on (4.6.0)

Added in 4.6.0. **Off by default.** No migration. Nothing is configured out of
the box; bearer-token login is unchanged.

## Turning it on (explicit admin decision, not done by default)

All of these must be set, otherwise SSO stays off (status `misconfigured`) and the
`/sso/*` routes return 404:

| Variable | Meaning |
|----------|---------|
| `CENTRALBRAIN_SSO=on` | feature flag (default `off`) |
| `CENTRALBRAIN_SSO_ISSUER` | `https://` issuer (discovery at `/.well-known/openid-configuration`) |
| `CENTRALBRAIN_SSO_CLIENT_ID` / `CENTRALBRAIN_SSO_CLIENT_SECRET` | confidential client registered at the IdP |
| `CENTRALBRAIN_SSO_REDIRECT_URI` | e.g. `https://brain.example.com/sso/callback` |
| `CENTRALBRAIN_SSO_SESSION_SECRET` | 32+ random characters for the session cookie HMAC |
| `CENTRALBRAIN_SSO_ALLOWED_DOMAINS` | optional, comma-separated email domains |
| `CENTRALBRAIN_SSO_SESSION_HOURS` | optional, default 12 (1–72) |
| `CENTRALBRAIN_SSO_LABEL` | optional button text |

Keep the secrets in `.env`, never in git. Check with `GET /api/sso/status`
(org admins; shows on/off and missing setting names, never values).

## Security model

- Authorization code + PKCE (S256), `state`, `nonce`; transaction cookie is
  signed and expires in 10 minutes.
- ID token verified against the issuer JWKS: signature (RS/ES/PS), `iss`, `aud`,
  `exp`, `iat`, `nonce`; `email_verified` must be `true`.
- The email must match **exactly one existing active human user** (case-insensitive).
  No auto-provisioning; service/bot accounts can never use SSO.
- SSO does not issue, rotate or reveal bearer tokens. It sets a separate signed
  `cb_sso_session` cookie (HttpOnly, SameSite=Lax, Secure when configured).
  Disabling the user or turning SSO off invalidates it on the next request.
- Audit: `sso.login` (user, issuer) and `sso.denied` (reason only; no email or claims).
- API and MCP keep using bearer tokens only.

## Rollback

No schema change: roll back by image only. Turning SSO off needs no rollback.
