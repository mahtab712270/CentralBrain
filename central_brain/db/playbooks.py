"""SOP playbooks (Wave B 4.3.0): versioned step-by-step procedures per space."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from central_brain.db.util import utc_now
from central_brain.models import (
    ForbiddenError,
    User,
    ValidationError,
    contains_prompt_injection,
    contains_secrets,
    validate_project,
)

STATUSES = ("draft", "published", "retired")
_LIST_CAP = 200
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_WORD = re.compile(r"[a-z0-9\u0980-\u09ff]{3,}")
_STOP = frozenset(
    "the and for how what when where who why which can does did are was were with from this that "
    "have has had you your our their into about should would could will shall not but any all".split()
)
_BODY_MAX = 40_000


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def make_slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:63].strip("-")
    return s


def _tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP}


def citation(slug: str, version: int) -> str:
    return f"playbook:{slug}@v{int(version)}"


class PlaybooksMixin:
    def can_edit_playbook(self, user: User, project: str) -> bool:
        if user.is_service:
            return False
        if user.is_org_admin:
            return True
        scopes = self.effective_project_scopes(user)  # type: ignore[attr-defined]
        return scopes.get(project) in {"write", "admin"}

    def _playbook_spaces(self, user: User, project: str = "") -> list[str]:
        spaces = self._viewer_spaces(user)  # type: ignore[attr-defined]
        if project:
            project = validate_project(project)
            if user.is_org_admin:
                return [project]
            if project not in spaces:
                raise ForbiddenError(f"Forbidden: no access to {project}")
            return [project]
        return list(spaces)

    # --- shaping -----------------------------------------------------------

    def _pb_version_dict(self, v: dict[str, Any], slug: str, with_body: bool) -> dict[str, Any]:
        out = {
            "version": int(v["version"]),
            "title": v["title"],
            "summary": v.get("summary") or "",
            "published": v.get("published_at") is not None,
            "published_at": _iso(v.get("published_at")),
            "created_at": _iso(v.get("created_at")),
            "citation": citation(slug, int(v["version"])),
        }
        if with_body:
            out["body"] = v["body"]
        return out

    def _pb_shape(self, conn: Any, row: dict[str, Any], user: User, *, version: int | None = None,
                  with_body: bool = True) -> dict[str, Any]:
        pid = int(row["id"])
        project = str(row["project"])
        can_edit = self.can_edit_playbook(user, project)
        versions = conn.execute(
            "SELECT * FROM playbook_versions WHERE playbook_id = %s ORDER BY version DESC", (pid,)
        ).fetchall()
        vis = [dict(v) for v in versions if can_edit or v.get("published_at") is not None]
        shown: dict[str, Any] | None = None
        if version is not None:
            shown = next((v for v in vis if int(v["version"]) == int(version)), None)
            if shown is None:
                raise KeyError(f"Playbook {pid} version {version} not found")
        elif row.get("current_version_id"):
            shown = next((v for v in vis if int(v["id"]) == int(row["current_version_id"])), None)
        if shown is None and vis and can_edit:
            shown = vis[0]  # writers see the latest draft when nothing is published
        slug = str(row["slug"])
        rec: dict[str, Any] = {
            "id": pid,
            "project": project,
            "slug": slug,
            "title": shown["title"] if shown else row["title"],
            "status": row["status"],
            "current_version": None,
            "created_at": _iso(row.get("created_at")),
            "updated_at": _iso(row.get("updated_at")),
            "can_edit": can_edit,
            "version": int(shown["version"]) if shown else None,
            "summary": (shown.get("summary") or "") if shown else "",
            "citation": citation(slug, int(shown["version"])) if shown else "",
            "versions": [self._pb_version_dict(v, slug, False) for v in vis],
        }
        if row.get("current_version_id"):
            cur = next((v for v in vis if int(v["id"]) == int(row["current_version_id"])), None)
            if cur is not None:
                rec["current_version"] = int(cur["version"])
        if with_body:
            rec["body"] = shown["body"] if shown else ""
        return rec

    # --- reads -------------------------------------------------------------

    def list_playbooks(self, user: User, *, project: str = "", q: str = "", status: str = "",
                       limit: int = 100) -> list[dict[str, Any]]:
        spaces = self._playbook_spaces(user, project)
        if not spaces:
            return []
        if status and status not in STATUSES:
            raise ValidationError("status must be draft, published, or retired")
        limit = max(1, min(int(limit or 100), _LIST_CAP))
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT * FROM playbooks WHERE project = ANY(%s) ORDER BY project, title LIMIT 1000",
                (spaces,),
            ).fetchall()
            needle = " ".join((q or "").split()).lower()
            out: list[dict[str, Any]] = []
            for r in rows:
                row = dict(r)
                can_edit = self.can_edit_playbook(user, str(row["project"]))
                if not can_edit and row["status"] != "published":
                    continue
                if status and row["status"] != status:
                    continue
                rec = self._pb_shape(conn, row, user, with_body=True)
                if needle:
                    hay = " ".join([rec["title"], rec["summary"], rec.get("body", ""), rec["slug"]]).lower()
                    if needle not in hay:
                        continue
                rec.pop("body", None)
                rec.pop("versions", None)
                out.append(rec)
                if len(out) >= limit:
                    break
            return out

    def get_playbook(self, playbook_id: int, *, user: User, version: int | None = None) -> dict[str, Any]:
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute("SELECT * FROM playbooks WHERE id = %s", (int(playbook_id),)).fetchone()
            return self._pb_visible(conn, row, user, playbook_id, version)

    def get_playbook_by_slug(self, project: str, slug: str, *, user: User,
                             version: int | None = None) -> dict[str, Any]:
        project = validate_project(project)
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT * FROM playbooks WHERE project = %s AND slug = %s", (project, slug.strip().lower())
            ).fetchone()
            return self._pb_visible(conn, row, user, slug, version)

    def _pb_visible(self, conn: Any, row: Any, user: User, ref: Any, version: int | None) -> dict[str, Any]:
        if row is None:
            raise KeyError(f"Playbook {ref} not found")
        spaces = self._viewer_spaces(user, conn)  # type: ignore[attr-defined]
        project = str(row["project"])
        if not user.is_org_admin and project not in spaces:
            raise KeyError(f"Playbook {ref} not found")
        if not self.can_edit_playbook(user, project) and row["status"] != "published":
            raise KeyError(f"Playbook {ref} not found")
        return self._pb_shape(conn, dict(row), user, version=version)

    # --- writes ------------------------------------------------------------

    def save_playbook(self, actor: User, *, playbook_id: int | None = None, project: str = "",
                      slug: str = "", title: str = "", body: str = "", summary: str = "",
                      publish: bool = False) -> dict[str, Any]:
        existing: dict[str, Any] | None = None
        if playbook_id:
            existing = self.get_playbook(int(playbook_id), user=actor)
            project = existing["project"]
        project = validate_project(project)
        self.require_project_access(actor, project, "write")  # type: ignore[attr-defined]
        if not self.can_edit_playbook(actor, project):
            raise ForbiddenError("Forbidden: only a space writer or org admin can edit playbooks")
        title = " ".join((title or "").split())[:200]
        if not title:
            raise ValidationError("title is required")
        body = (body or "").replace("\r\n", "\n").strip()
        if not body:
            raise ValidationError("body (the steps) is required")
        if len(body) > _BODY_MAX:
            raise ValidationError("body is too long (limit 40,000 characters)")
        summary = " ".join((summary or "").split())[:500]
        for field, text in (("title", title), ("summary", summary), ("body", body)):
            if contains_secrets(text):
                raise ValidationError(f"Refusing to store a playbook {field} that looks like a secret")
            if contains_prompt_injection(text):
                raise ValidationError(
                    f"Refusing to store a playbook {field} that reads like instructions to the AI"
                )
        now = utc_now()
        with self.connect() as conn:  # type: ignore[attr-defined]
            if existing is None:
                slug = (slug or "").strip().lower() or make_slug(title)
                if not _SLUG.match(slug):
                    raise ValidationError("slug must be lowercase letters, digits and dashes")
                dup = conn.execute(
                    "SELECT id FROM playbooks WHERE project = %s AND slug = %s", (project, slug)
                ).fetchone()
                if dup is not None:
                    raise ValidationError(f"A playbook '{slug}' already exists in {project}")
                prow = conn.execute(
                    """
                    INSERT INTO playbooks (project, slug, title, status, created_by, created_at, updated_at)
                    VALUES (%s, %s, %s, 'draft', %s, %s, %s) RETURNING id
                    """,
                    (project, slug, title, actor.id, now, now),
                ).fetchone()
                assert prow is not None
                pid = int(prow["id"])
            else:
                pid = int(existing["id"])
                slug = existing["slug"]
                if existing["status"] == "retired":
                    raise ValidationError("a retired playbook cannot be edited")
            nrow = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS n FROM playbook_versions WHERE playbook_id = %s",
                (pid,),
            ).fetchone()
            assert nrow is not None
            vn = int(nrow["n"])
            conn.execute(
                """
                INSERT INTO playbook_versions (playbook_id, version, title, body, summary, created_by, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (pid, vn, title, body, summary, actor.id, now),
            )
            conn.execute(
                "UPDATE playbooks SET title = %s, updated_at = %s WHERE id = %s", (title, now, pid)
            )
            conn.commit()
        self.write_audit(  # type: ignore[attr-defined]
            action="playbooks.update" if existing else "playbooks.create",
            user=actor, project=project, target_type="playbook", target_id=str(pid),
            detail={"slug": slug, "version": vn},
        )
        if publish:
            return self.publish_playbook(actor, pid, version=vn)
        return self.get_playbook(pid, user=actor, version=vn)

    def publish_playbook(self, actor: User, playbook_id: int, *, version: int | None = None) -> dict[str, Any]:
        rec = self.get_playbook(int(playbook_id), user=actor)
        project = rec["project"]
        self.require_project_access(actor, project, "write")  # type: ignore[attr-defined]
        if not self.can_edit_playbook(actor, project):
            raise ForbiddenError("Forbidden: only a space writer or org admin can publish playbooks")
        if rec["status"] == "retired":
            raise ValidationError("a retired playbook cannot be published")
        target = int(version) if version else (rec["versions"][0]["version"] if rec["versions"] else 0)
        if not target:
            raise ValidationError("nothing to publish")
        now = utc_now()
        with self.connect() as conn:  # type: ignore[attr-defined]
            v = conn.execute(
                "SELECT id FROM playbook_versions WHERE playbook_id = %s AND version = %s",
                (int(playbook_id), target),
            ).fetchone()
            if v is None:
                raise KeyError(f"Playbook {playbook_id} version {target} not found")
            conn.execute(
                "UPDATE playbook_versions SET published_at = COALESCE(published_at, %s), "
                "published_by = COALESCE(published_by, %s) WHERE id = %s",
                (now, actor.id, int(v["id"])),
            )
            conn.execute(
                "UPDATE playbooks SET status = 'published', current_version_id = %s, updated_at = %s WHERE id = %s",
                (int(v["id"]), now, int(playbook_id)),
            )
            conn.commit()
        self.write_audit(  # type: ignore[attr-defined]
            action="playbooks.publish", user=actor, project=project, target_type="playbook",
            target_id=str(playbook_id), detail={"slug": rec["slug"], "version": target},
        )
        return self.get_playbook(int(playbook_id), user=actor)

    def retire_playbook(self, actor: User, playbook_id: int) -> dict[str, Any]:
        rec = self.get_playbook(int(playbook_id), user=actor)
        self.require_project_access(actor, rec["project"], "write")  # type: ignore[attr-defined]
        if not self.can_edit_playbook(actor, rec["project"]):
            raise ForbiddenError("Forbidden: only a space writer or org admin can retire playbooks")
        with self.connect() as conn:  # type: ignore[attr-defined]
            conn.execute(
                "UPDATE playbooks SET status = 'retired', updated_at = %s WHERE id = %s",
                (utc_now(), int(playbook_id)),
            )
            conn.commit()
        self.write_audit(  # type: ignore[attr-defined]
            action="playbooks.retire", user=actor, project=rec["project"], target_type="playbook",
            target_id=str(playbook_id), detail={"slug": rec["slug"]},
        )
        return self.get_playbook(int(playbook_id), user=actor)

    # --- grounded answers --------------------------------------------------

    def playbooks_for_question(self, question: str, *, user: User, limit: int = 3) -> list[dict[str, Any]]:
        """Published playbooks (current version) that answer a question. Best-effort, never raises.

        A playbook qualifies when at least two significant question words appear in
        its title/summary and most of the question's words appear in the text.
        """
        try:
            q = _tokens(question)
            if len(q) < 1:
                return []
            spaces = self._viewer_spaces(user)  # type: ignore[attr-defined]
            if not spaces:
                return []
            with self.connect() as conn:  # type: ignore[attr-defined]
                rows = conn.execute(
                    """
                    SELECT p.id, p.project, p.slug, p.title, v.version, v.summary, v.body
                      FROM playbooks p
                      JOIN playbook_versions v ON v.id = p.current_version_id
                     WHERE p.project = ANY(%s) AND p.status = 'published'
                     LIMIT 500
                    """,
                    (spaces,),
                ).fetchall()
            scored: list[tuple[float, dict[str, Any]]] = []
            for r in rows:
                head = _tokens(f"{r['title']} {r['summary']} {r['slug'].replace('-', ' ')}")
                allt = head | _tokens(r["body"])
                hh, ha = len(q & head), len(q & allt)
                need_head = 1 if len(q) <= 2 else 2
                if hh >= need_head and ha / len(q) >= 0.6:
                    scored.append((hh * 2 + ha / len(q), dict(r)))
            scored.sort(key=lambda t: -t[0])
            out = []
            for _s, r in scored[: max(1, min(int(limit), 5))]:
                steps = [ln.strip() for ln in str(r["body"]).split("\n") if ln.strip()]
                out.append({
                    "playbook_id": int(r["id"]), "space": r["project"], "slug": r["slug"],
                    "title": r["title"], "version": int(r["version"]),
                    "citation": citation(r["slug"], int(r["version"])),
                    "summary": r["summary"] or "",
                    "lead": " ".join(steps[:3])[:400],
                })
            return out
        except Exception:  # noqa: BLE001 - playbook citations must never break Q&A
            return []
