"""Google Drive API connector (read-only): native Docs/Sheets exported as text,
plus .md/.txt/.docx/.pdf files, from one selected folder (recursive).

Credentials: an OAuth client ("Desktop app", scope ``drive.readonly``) and a
refresh token, stored together as JSON in data/secrets/ (``secret_ref``):
``{"client_id": "...", "client_secret": "...", "refresh_token": "..."}``.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from central_brain.capabilities.connectors import http_api
from central_brain.capabilities.connectors.base import FetchedItem, Listing, read_secret
from central_brain.capabilities.connectors.normalize import MAX_BYTES
from central_brain.models import ValidationError

API = "https://www.googleapis.com/drive/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
_ID = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
FOLDER = "application/vnd.google-apps.folder"
EXPORTS = {
    "application/vnd.google-apps.document": ("text/plain", ".txt"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".txt"),
}
DOWNLOADS = {
    "text/markdown": ".md", "text/plain": ".txt", "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/html": ".html",
}


class DriveAdapter:
    kind = "gdrive"

    def __init__(self, config: dict, secret_ref: str = "", *, client: httpx.Client | None = None,
                 sleep=time.sleep) -> None:
        folder = str(config.get("folder_id", "")).strip()
        if not _ID.match(folder):
            raise ValidationError("folder_id must be the ID from the Drive folder URL")
        self.folder_id = folder
        self.secret_ref = secret_ref
        self._client = client
        self._sleep = sleep
        self._token: str | None = None
        self._max_depth = int(config.get("max_depth", 5))

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=30.0, follow_redirects=True)
        return self._client

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            try:
                cred = json.loads(read_secret(self.secret_ref))
            except ValueError as exc:
                raise ValidationError("Drive secret must be JSON with client_id, client_secret, refresh_token") from exc
            resp = self._http().post(TOKEN_URL, data={
                "client_id": cred.get("client_id", ""), "client_secret": cred.get("client_secret", ""),
                "refresh_token": cred.get("refresh_token", ""), "grant_type": "refresh_token",
            })
            if resp.status_code != 200:
                raise http_api.ApiError(f"Google token refresh failed (HTTP {resp.status_code})")
            self._token = str(resp.json().get("access_token", ""))
        return {"Authorization": f"Bearer {self._token}", "User-Agent": http_api.USER_AGENT}

    def _list_folder(self, folder_id: str) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        page = None
        while True:
            params = {"q": f"'{folder_id}' in parents and trashed = false",
                      "fields": "nextPageToken, files(id, name, mimeType, version, modifiedTime, size, webViewLink)",
                      "pageSize": 200, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
            if page:
                params["pageToken"] = page
            data = http_api.get(self._http(), f"{API}/files", headers=self._headers(), params=params,
                                sleep=self._sleep).json()
            files.extend(data.get("files", []))
            page = data.get("nextPageToken")
            if not page:
                return files

    def list_changed(self, known: dict[str, str], max_items: int) -> Listing:
        items: list[FetchedItem] = []
        all_ids: set[str] = set()
        complete = True
        queue: list[tuple[str, str, int]] = [(self.folder_id, "", 0)]
        while queue:
            fid, prefix, depth = queue.pop(0)
            for f in self._list_folder(fid):
                mime = str(f.get("mimeType", ""))
                name = str(f.get("name", ""))
                if mime == FOLDER:
                    if depth < self._max_depth:
                        queue.append((str(f["id"]), f"{prefix}{name}/", depth + 1))
                    continue
                if mime in EXPORTS:
                    ext = EXPORTS[mime][1]
                elif mime in DOWNLOADS:
                    ext = DOWNLOADS[mime]
                    if int(f.get("size") or 0) > MAX_BYTES:
                        continue
                else:
                    continue
                ext_id = str(f["id"])
                all_ids.add(ext_id)
                version = str(f.get("version") or f.get("modifiedTime") or "")
                if known.get(ext_id) == version:
                    continue
                if len(items) >= max_items:
                    complete = False
                    continue
                items.append(FetchedItem(external_id=ext_id, version=version, title=f"{prefix}{name}",
                                         url=str(f.get("webViewLink") or ""), ext=ext,
                                         modified_at=str(f.get("modifiedTime") or ""), mime=mime))
        return Listing(items=items, complete=complete, all_ids=all_ids)

    def load(self, item: FetchedItem) -> FetchedItem:
        mime = item.mime
        if mime in EXPORTS:
            resp = http_api.get(self._http(), f"{API}/files/{item.external_id}/export", headers=self._headers(),
                                params={"mimeType": EXPORTS[mime][0]}, sleep=self._sleep)
        else:
            resp = http_api.get(self._http(), f"{API}/files/{item.external_id}", headers=self._headers(),
                                params={"alt": "media", "supportsAllDrives": "true"}, sleep=self._sleep)
        item.data = resp.content
        return item
