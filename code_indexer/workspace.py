"""Select the files to index, hash them (own SHA-256 manifest, no git) and mirror code files into a work copy."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path

# Files Graphify parses (copied into the work tree). Views only with --include-views.
CODE_SUFFIXES = frozenset({".cs", ".vb", ".js", ".jsx", ".ts", ".tsx", ".py", ".java", ".go", ".kt", ".php"})
VIEW_SUFFIXES = frozenset({".cshtml", ".razor", ".vbhtml"})
# Files only our enrichers read, in place (keys / names only). Never copied, never given to Graphify.
META_SUFFIXES = frozenset({".csproj", ".vbproj", ".edmx", ".config", ".json", ".env"})
SKIP_DIRS = frozenset({".git", ".svn", ".hg", ".vs", ".idea", ".vscode", "bin", "obj", "node_modules", "packages",
                       "graphify-out", "__pycache__", ".venv", "venv", "dist", "build", "TestResults"})
DEFAULT_EXCLUDES = ("*.min.js", "*.designer.cs", "*.Designer.cs", "*/Scripts/jquery*", "*/Scripts/bootstrap*",
                    "*/wwwroot/lib/*", "*/Scripts/kendo*", "*AssemblyInfo.cs", "*.g.cs", "*.g.i.cs")
MAX_FILE_BYTES = 2_000_000


@dataclass
class FileSet:
    root: Path
    code: dict[str, str] = field(default_factory=dict)  # rel path -> sha256
    meta: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)

    @property
    def all(self) -> dict[str, str]:
        return {**self.code, **self.meta}


def is_meta(name: str) -> bool:
    low = name.lower()
    if low.startswith(".env"):
        return True
    if low.endswith(".json"):
        return low.startswith("appsettings")
    if low in ("packages.config", "web.config", "app.config") or (low.startswith("web.") and low.endswith(".config")):
        return True
    return Path(low).suffix in (".csproj", ".vbproj", ".edmx")


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def scan(root: Path, *, include_views: bool = False, excludes: tuple[str, ...] = ()) -> FileSet:
    root = root.resolve()
    fs = FileSet(root=root)
    pats = DEFAULT_EXCLUDES + tuple(excludes)
    code_suffixes = CODE_SUFFIXES | (VIEW_SUFFIXES if include_views else frozenset())

    def skip(reason: str) -> None:
        fs.skipped[reason] = fs.skipped.get(reason, 0) + 1

    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name)
        except OSError:
            skip("unreadable_dir")
            continue
        for p in entries:
            if p.is_symlink():
                skip("symlink")
                continue
            if p.is_dir():
                if p.name in SKIP_DIRS or p.name.lower() in SKIP_DIRS:
                    skip("dir")
                else:
                    stack.append(p)
                continue
            rel = p.relative_to(root).as_posix()
            if any(fnmatch.fnmatch("/" + rel, pat) or fnmatch.fnmatch(p.name, pat) for pat in pats):
                skip("excluded")
                continue
            suf = p.suffix.lower()
            if suf in VIEW_SUFFIXES and not include_views:
                skip("view")
                continue
            try:
                size = p.stat().st_size
            except OSError:
                skip("unreadable")
                continue
            if size > MAX_FILE_BYTES:
                skip("too_large")
                continue
            if suf in code_suffixes:
                fs.code[rel] = _sha(p)
            elif is_meta(p.name):
                fs.meta[rel] = _sha(p)
    return fs


def snapshot_id(files: dict[str, str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(f"{rel}\0{files[rel]}\n".encode())
    return h.hexdigest()[:16]


def diff(old: dict[str, str], new: dict[str, str], prefix: str) -> list[dict[str, str]]:
    out = []
    for rel in sorted(set(old) | set(new)):
        o, n = old.get(rel), new.get(rel)
        if o == n:
            continue
        change = "added" if o is None else "removed" if n is None else "modified"
        out.append({"path": f"{prefix}{rel}", "change": change, "old_hash": (o or "")[:16], "new_hash": (n or "")[:16]})
    return out


def load_manifest(path: Path) -> dict[str, str] | None:
    try:
        data = json.loads(path.read_text("utf-8"))
        files = data.get("files")
        return dict(files) if isinstance(files, dict) else None
    except (OSError, ValueError):
        return None


def save_manifest(path: Path, files: dict[str, str], snap: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"snapshot_id": snap, "files": files}, sort_keys=True), "utf-8")
    tmp.replace(path)


def mirror(fs: FileSet, dest: Path) -> dict[str, int]:
    """Make ``dest`` hold exactly the code files of ``fs`` (copy new/changed, delete the rest)."""
    dest.mkdir(parents=True, exist_ok=True)
    stats = {"copied": 0, "deleted": 0, "kept": 0}
    want = set(fs.code)
    for p in sorted(dest.rglob("*"), reverse=True):
        if "graphify-out" in p.relative_to(dest).parts:
            continue
        rel = p.relative_to(dest).as_posix()
        if p.is_file() and rel not in want:
            p.unlink()
            stats["deleted"] += 1
        elif p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    for rel, sha in fs.code.items():
        tgt = dest / rel
        if tgt.is_file() and tgt.stat().st_size == (fs.root / rel).stat().st_size and _sha(tgt) == sha:
            stats["kept"] += 1
            continue
        tgt.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(fs.root / rel, tgt)
        stats["copied"] += 1
    return stats
