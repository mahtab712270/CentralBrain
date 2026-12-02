"""GitHub connector (read-only): README, docs/ and ADR files from selected repos.

Credentials: a fine-grained personal access token with **Contents: read-only**
on the selected repositories, stored as a file in data/secrets/ (``secret_ref``).
"""

from __future__ import annotations

import base64
import re
import time

import httpx

from central_brain.capabilities.connectors import http_api
from central_brain.capabilities.connectors.base import FetchedItem, Listing, read_secret
from central_brain.capabilities.connectors.normalize import MAX_BYTES
from central_brain.models import ValidationError

API = "https://api.github.com"
_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
DEFAULT_PATHS = ["README.md", "docs/", "doc/", "adr/", "adrs/", "architecture/", "CHANGELOG.md"]
TEXT_EXTS = {".md", ".markdown", ".txt"}


class GitHubAdapter:
    kind = "github"

    def __init__(self, config: dict, secret_ref: str = "", *, client: httpx.Client | None = None,
                 sleep=time.sleep) -> None:
        repo = str(config.get("repo", "")).strip()
        if not _REPO.match(repo):
            raise ValidationError("repo must look like owner/name")
        self.repo = repo
        self.branch = str(config.get("branch", "") or "").strip()
        paths = config.get("paths") or DEFAULT_PATHS
        if isinstance(paths, str):
            paths = [p.strip() for p in paths.split(",")]
        self.paths = [p.lstrip("/") for p in paths if p and ".." not in p]
        self.secret_ref = secret_ref
        self._client = client
        self._sleep = sleep

    def _headers(self) -> dict[str, str]:
        token = read_secret(self.secret_ref)
        return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": http_api.USER_AGENT}

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=30.0, follow_redirects=True)
        return self._client

    def _wanted(self, path: str) -> bool:
        ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if ext not in TEXT_EXTS:
            return False
        return any(path == p or (p.endswith("/") and path.startswith(p)) for p in self.paths)

    def list_changed(self, known: dict[str, str], max_items: int) -> Listing:
        h = self._headers()
        branch = self.branch
        if not branch:
            info = http_api.get(self._http(), f"{API}/repos/{self.repo}", headers=h, sleep=self._sleep).json()
            branch = str(info.get("default_branch") or "main")
        tree = http_api.get(self._http(), f"{API}/repos/{self.repo}/git/trees/{branch}",
                            headers=h, params={"recursive": "1"}, sleep=self._sleep).json()
        items: list[FetchedItem] = []
        all_ids: set[str] = set()
        complete = not bool(tree.get("truncated"))
        for entry in tree.get("tree", []):
            path = str(entry.get("path", ""))
            if entry.get("type") != "blob" or not self._wanted(path):
                continue
            all_ids.add(path)
            if int(entry.get("size") or 0) > MAX_BYTES:
                continue
            sha = str(entry.get("sha", ""))
            if known.get(path) == sha:
                continue
            if len(items) >= max_items:
                complete = False
                continue
            items.append(FetchedItem(external_id=path, version=sha, title=f"{self.repo}/{path}",
                                     url=f"https://github.com/{self.repo}/blob/{branch}/{path}",
                                     ext="." + path.rsplit(".", 1)[-1].lower()))
        return Listing(items=items, complete=complete, all_ids=all_ids)

    def load(self, item: FetchedItem) -> FetchedItem:
        blob = http_api.get(self._http(), f"{API}/repos/{self.repo}/git/blobs/{item.version}",
                            headers=self._headers(), sleep=self._sleep).json()
        if blob.get("encoding") == "base64":
            item.data = base64.b64decode(blob.get("content") or "")
        else:
            item.data = str(blob.get("content") or "").encode("utf-8")
        return item
