"""Read-only folder connector (e.g. a Drive-for-desktop synced folder mounted at /sources)."""

from __future__ import annotations

import os
from pathlib import Path

from central_brain.capabilities.connectors.base import FetchedItem, Listing
from central_brain.capabilities.connectors.normalize import MAX_BYTES, SUPPORTED_EXTS
from central_brain.models import ValidationError

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "$RECYCLE.BIN", ".tmp.drivedownload", ".tmp.driveupload"}


def safe_external_id(path: str) -> str:
    """The relative path, or a stable hash of it when the path itself contains PII."""
    import hashlib

    from central_brain.capabilities.connectors.scrub import redact_pii

    if redact_pii(path)[1]:
        return "h:" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:40]
    return path


def allowed_roots() -> list[Path]:
    raw = os.environ.get("CENTRALBRAIN_CONNECTOR_ROOTS") or "/sources"
    return [Path(p).resolve() for p in raw.split(os.pathsep if ";" not in raw else ";") if p.strip()]


def resolve_folder(path: str) -> Path:
    p = Path((path or "").strip())
    if not str(p) or str(p) == ".":
        raise ValidationError("Folder path is required")
    roots = allowed_roots()
    if not p.is_absolute():
        p = roots[0] / p
    rp = p.resolve()
    if not any(rp == r or r in rp.parents for r in roots):
        raise ValidationError("Folder must be inside an allowed connector root (CENTRALBRAIN_CONNECTOR_ROOTS)")
    return rp


class FolderAdapter:
    kind = "folder"

    def __init__(self, config: dict) -> None:
        self.root = resolve_folder(str(config.get("path", "")))
        exts = config.get("include") or sorted(SUPPORTED_EXTS)
        if isinstance(exts, str):
            exts = [e.strip() for e in exts.split(",")]
        self.exts = {("." + e.lstrip(".")).lower() for e in exts if e} & SUPPORTED_EXTS
        self.recursive = bool(config.get("recursive", True))

    def _walk(self):
        if not self.root.is_dir():
            raise ValidationError("Folder not found or not mounted")
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
            if not self.recursive:
                dirnames[:] = []
            for name in sorted(filenames):
                if name.startswith(("~$", ".")):
                    continue
                full = Path(dirpath) / name
                if full.is_symlink():
                    continue
                yield full

    def list_changed(self, known: dict[str, str], max_items: int) -> Listing:
        items: list[FetchedItem] = []
        all_ids: set[str] = set()
        complete = True
        for full in self._walk():
            ext = full.suffix.lower()
            if ext not in self.exts:
                continue
            path = full.relative_to(self.root).as_posix()
            rel = safe_external_id(path)
            all_ids.add(rel)
            try:
                st = full.stat()
            except OSError:
                continue
            version = f"{st.st_mtime_ns}-{st.st_size}"
            if known.get(rel) == version:
                continue
            if len(items) >= max_items:
                complete = False
                continue
            items.append(FetchedItem(external_id=rel, version=version, title=full.name,
                                     url=f"folder:{rel}", ext=ext, locator=path))
        return Listing(items=items, complete=complete, all_ids=all_ids)

    def load(self, item: FetchedItem) -> FetchedItem:
        full = (self.root / (item.locator or item.external_id)).resolve()
        if self.root not in full.parents:
            raise ValidationError("path escapes the connector folder")
        if full.stat().st_size > MAX_BYTES:
            item.data = b"\x00" * (MAX_BYTES + 1)  # normalize() reports "larger than 5 MB"
            return item
        item.data = full.read_bytes()
        return item


class FakeAdapter:
    """Test adapter: items come from config['items'] = [{id, version, title, text, ext}]."""

    kind = "fake"
    calls: list[str] = []

    def __init__(self, config: dict) -> None:
        self.config = config

    def list_changed(self, known: dict[str, str], max_items: int) -> Listing:
        if self.config.get("fail"):
            raise RuntimeError("fake adapter failure")
        items = []
        all_ids = set()
        complete = True
        for raw in self.config.get("items", []):
            all_ids.add(raw["id"])
            if known.get(raw["id"]) == str(raw.get("version", "1")):
                continue
            if len(items) >= max_items:
                complete = False
            else:
                items.append(FetchedItem(external_id=raw["id"], version=str(raw.get("version", "1")),
                                         title=raw.get("title", raw["id"]), url=f"fake:{raw['id']}",
                                         ext=raw.get("ext", ".md"),
                                         data=str(raw.get("text", "")).encode("utf-8")))
        return Listing(items=items, complete=complete, all_ids=all_ids)

    def load(self, item: FetchedItem) -> FetchedItem:
        FakeAdapter.calls.append(item.external_id)
        return item


def make_adapter(kind: str, config: dict, secret_ref: str = ""):
    if kind == "folder":
        return FolderAdapter(config)
    if kind == "fake":
        return FakeAdapter(config)
    if kind == "github":
        from central_brain.capabilities.connectors.github import GitHubAdapter

        return GitHubAdapter(config, secret_ref)
    if kind == "gdrive":
        from central_brain.capabilities.connectors.gdrive import DriveAdapter

        return DriveAdapter(config, secret_ref)
    if kind == "gmail":
        from central_brain.capabilities.connectors.gmail import GmailAdapter

        return GmailAdapter(config, secret_ref)
    raise ValidationError(f"Connector kind '{kind}' is not available yet")
