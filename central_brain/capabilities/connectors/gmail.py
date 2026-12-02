"""Gmail connector, label-only (read-only, Phase 11.5).

Only messages the owner puts under one label (default ``CentralBrain``) are read.
Credentials: an OAuth client + refresh token for scope ``gmail.readonly``, stored as
JSON in data/secrets/ (``secret_ref``): ``{"client_id", "client_secret", "refresh_token"}``.

Privacy: sender/recipient headers are never read into the item; the subject is
PII-redacted before it is used as a title; attachments are ignored; quoted replies and
signatures are dropped. The body then goes through the normal scrub (secrets rejected,
PII redacted) and arrives as a draft.
"""

from __future__ import annotations

import base64
import json
import re
import time
from typing import Any

import httpx

from central_brain.capabilities.connectors import http_api
from central_brain.capabilities.connectors.base import FetchedItem, Listing, read_secret
from central_brain.capabilities.connectors.scrub import redact_pii
from central_brain.models import ValidationError

API = "https://gmail.googleapis.com/gmail/v1/users/me"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DEFAULT_LABEL = "CentralBrain"
_LABEL = re.compile(r"^[\w .\-/]{1,100}$")
_QUOTE_START = re.compile(r"^(On .{3,200} wrote:|-{2,}\s*Original Message\s*-{2,}|From: .+)$", re.I)
MAX_BODY = 200_000


def _b64url(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def strip_quotes_and_signature(text: str) -> str:
    out: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if s == "--" or line.startswith("-- ") or _QUOTE_START.match(s):
            break
        if s.startswith(">"):
            continue
        out.append(line)
    return "\n".join(out).strip()


def _walk_parts(part: dict[str, Any], plain: list[str], html: list[str]) -> None:
    if part.get("filename"):
        return  # attachment: never read
    mime = str(part.get("mimeType", ""))
    data = (part.get("body") or {}).get("data")
    if data and mime == "text/plain":
        plain.append(_b64url(data).decode("utf-8", errors="replace"))
    elif data and mime == "text/html":
        html.append(_b64url(data).decode("utf-8", errors="replace"))
    for sub in part.get("parts") or []:
        _walk_parts(sub, plain, html)


class GmailAdapter:
    kind = "gmail"

    def __init__(self, config: dict, secret_ref: str = "", *, client: httpx.Client | None = None,
                 sleep=time.sleep) -> None:
        label = str(config.get("label") or DEFAULT_LABEL).strip()
        if not _LABEL.match(label) or label.upper() in ("INBOX", "SENT", "ALL", "SPAM", "TRASH", "IMPORTANT", "STARRED"):
            raise ValidationError("label: use a dedicated user label such as 'CentralBrain' (not INBOX/SENT/...)")
        self.label = label
        self.secret_ref = secret_ref
        self._client = client
        self._sleep = sleep
        self._token: str | None = None

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=30.0, follow_redirects=True)
        return self._client

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            try:
                cred = json.loads(read_secret(self.secret_ref))
            except ValueError as exc:
                raise ValidationError("Gmail secret must be JSON with client_id, client_secret, refresh_token") from exc
            resp = self._http().post(TOKEN_URL, data={
                "client_id": cred.get("client_id", ""), "client_secret": cred.get("client_secret", ""),
                "refresh_token": cred.get("refresh_token", ""), "grant_type": "refresh_token",
            })
            if resp.status_code != 200:
                raise http_api.ApiError(f"Google token refresh failed (HTTP {resp.status_code})")
            self._token = str(resp.json().get("access_token", ""))
        return {"Authorization": f"Bearer {self._token}", "User-Agent": http_api.USER_AGENT}

    def _label_id(self) -> str:
        data = http_api.get(self._http(), f"{API}/labels", headers=self._headers(), sleep=self._sleep).json()
        for lab in data.get("labels", []):
            if str(lab.get("name", "")).lower() == self.label.lower() and lab.get("type", "user") == "user":
                return str(lab["id"])
        raise ValidationError(f"Gmail label '{self.label}' not found; create it and label the emails to share")

    def list_changed(self, known: dict[str, str], max_items: int) -> Listing:
        label_id = self._label_id()
        items: list[FetchedItem] = []
        all_ids: set[str] = set()
        complete = True
        page = None
        while True:
            params: dict[str, Any] = {"labelIds": label_id, "maxResults": 100}
            if page:
                params["pageToken"] = page
            data = http_api.get(self._http(), f"{API}/messages", headers=self._headers(), params=params,
                                sleep=self._sleep).json()
            for m in data.get("messages", []):
                mid = str(m["id"])
                all_ids.add(mid)
                if known.get(mid) == "1":  # Gmail messages are immutable
                    continue
                if len(items) >= max_items:
                    complete = False
                    continue
                items.append(FetchedItem(external_id=mid, version="1", title="email", url=f"gmail:{mid}", ext=".txt"))
            page = data.get("nextPageToken")
            if not page:
                break
        return Listing(items=items, complete=complete, all_ids=all_ids)

    def load(self, item: FetchedItem) -> FetchedItem:
        msg = http_api.get(self._http(), f"{API}/messages/{item.external_id}", headers=self._headers(),
                           params={"format": "full"}, sleep=self._sleep).json()
        payload = msg.get("payload") or {}
        subject = ""
        for h in payload.get("headers") or []:
            if str(h.get("name", "")).lower() == "subject":
                subject = str(h.get("value", ""))
        plain: list[str] = []
        html: list[str] = []
        _walk_parts(payload, plain, html)
        if plain:
            body = "\n\n".join(plain)
        elif html:
            from central_brain.capabilities.connectors.normalize import to_text

            body = to_text("\n".join(html).encode("utf-8"), ".html")
        else:
            body = ""
        body = strip_quotes_and_signature(body)[:MAX_BODY]
        safe_subject = redact_pii(subject)[0].strip()[:150] or "(no subject)"
        item.title = f"Email: {safe_subject}"
        item.text = f"# {safe_subject}\n\n{body}" if body else ""
        return item
