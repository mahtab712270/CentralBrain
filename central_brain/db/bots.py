"""Phase 11.2: bot identities (``service`` users with a ``bot_profiles`` row).

* Registry: team, responsible human, purpose, platform, default project, status.
* Overlap rotation: a second (pending) token lives in ``user_tokens``; the bot's
  current token keeps working for up to 72 h. The pending token becomes the
  primary ``users.token_hash`` on its first use (old token stops), or when the
  overlap ends (old token stops; the new one keeps working).
* Quarantine: the bot's tokens stop working and its pending drafts are hidden
  from the review queue until released.
* Limits (per bot, jsonb): searches/min, writes/hour, drafts/day, optional tool
  allow-list.
* Write policy: bot writes to ``client``/``shared`` spaces become drafts; only
  humans confirm drafts there. Bot writes to private/team spaces save directly.
"""

from __future__ import annotations

import json
import os
import secrets
from typing import Any, Optional

import psycopg

from central_brain.models import ForbiddenError, User, ValidationError, hash_token

ROTATION_OVERLAP_HOURS = 72
EXPIRY_WARN_DAYS = 14
DEFAULT_LIMITS: dict[str, int] = {"search_per_min": 120, "writes_per_hour": 60, "drafts_per_day": 200}
DRAFT_ONLY_KINDS = ("client", "shared")
_OFF = ("0", "false", "no", "off")


def bot_draft_policy_enabled() -> bool:
    raw = (os.environ.get("CENTRALBRAIN_BOT_DRAFT_POLICY") or "").strip().lower()
    return raw not in _OFF


def _iso(v: Any) -> str:
    return v.isoformat() if hasattr(v, "isoformat") else ("" if v is None else str(v))


def normalize_limits(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except ValueError as exc:
            raise ValidationError("limits must be JSON") from exc
    raw = dict(raw or {})
    out: dict[str, Any] = {}
    for key, default in DEFAULT_LIMITS.items():
        val = raw.get(key, default)
        try:
            ival = int(val)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"{key} must be a whole number") from exc
        if ival < 1 or ival > 100000:
            raise ValidationError(f"{key} must be between 1 and 100000")
        out[key] = ival
    tools = raw.get("tools")
    if tools:
        if isinstance(tools, str):
            tools = [t.strip() for t in tools.replace("\n", ",").split(",")]
        out["tools"] = sorted({str(t).strip() for t in tools if str(t).strip()})
    return out


class BotsMixin:
    # --- registry ----------------------------------------------------------

    def get_bot_profile(self, user_id: int) -> Optional[dict[str, Any]]:
        try:
            with self.connect() as conn:
                row = conn.execute(
                    """
                    SELECT bp.*, t.slug AS team, o.username AS owner_username
                      FROM bot_profiles bp
                      LEFT JOIN teams t ON t.id = bp.team_id
                      LEFT JOIN users o ON o.id = bp.owner_user_id
                     WHERE bp.user_id = %s
                    """,
                    (user_id,),
                ).fetchone()
        except psycopg.errors.UndefinedTable:
            return None
        if row is None:
            return None
        d = dict(row)
        d["limits"] = normalize_limits(d.get("limits") or {})
        for k in ("created_at", "updated_at", "quarantined_at"):
            d[k] = _iso(d.get(k))
        return d

    def bot_limits(self, user: User) -> dict[str, Any]:
        prof = self.get_bot_profile(user.id) if user.is_service else None
        return dict(prof["limits"]) if prof else dict(DEFAULT_LIMITS)

    def create_bot(
        self,
        username: str,
        *,
        owner_user_id: int,
        team: str = "",
        display_name: str = "",
        purpose: str = "",
        platform: str = "grok",
        default_project: str = "",
        limits: Any = None,
        actor: User | None = None,
    ) -> tuple[User, str, str]:
        """Create a bot: service user + profile + team membership + private space.

        Returns (user, token, private_space). The token is shown once and never stored.
        """
        owner = self.get_user_by_id(owner_user_id)
        if owner is None or owner.is_service or owner.status != "active":
            raise ValidationError("The responsible person must be an active human user")
        team_row = self.get_team(team) if team else None
        if team and team_row is None:
            raise ValidationError(f"Team '{team}' not found")
        lim = normalize_limits(limits)
        user, token = self.create_user(
            username, role="service", display_name=display_name or username, notes=(purpose or "")[:500],
            actor=actor,
        )
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_profiles (user_id, team_id, owner_user_id, purpose, platform,
                                          default_project, limits)
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (user.id, team_row["id"] if team_row else None, owner.id, (purpose or "")[:500],
                 (platform or "grok")[:40], (default_project or "")[:100], json.dumps(lim)),
            )
            conn.commit()
        if team_row:
            self.add_team_member(team_row["slug"], user.id, "member")
        space = self.ensure_private_space(user.id, owner.id, actor=actor)
        self.write_audit(action="bot.create", user=actor, target_type="user", target_id=str(user.id),
                         detail={"team": team or None, "owner": owner.username, "space": space})
        return user, token, space

    def list_bots(self, *, owner_user_id: int | None = None) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = "WHERE u.role = 'service'"
        if owner_user_id is not None:
            where += " AND bp.owner_user_id = %s"
            params.append(owner_user_id)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT u.id, u.username, u.display_name, u.status AS user_status,
                       u.token_expires_at, u.token_revoked_at, u.token_rotated_at, u.token_last_used_at,
                       bp.status, bp.purpose, bp.platform, bp.default_project, bp.limits,
                       bp.owner_user_id, o.username AS owner_username, t.slug AS team,
                       (SELECT COUNT(*) FROM user_tokens ut WHERE ut.user_id = u.id
                          AND ut.revoked_at IS NULL) AS pending_tokens,
                       (SELECT MIN(ut.created_at) FROM user_tokens ut WHERE ut.user_id = u.id
                          AND ut.revoked_at IS NULL) AS pending_since,
                       (SELECT COUNT(*) FROM memory_drafts d WHERE d.user_id = u.id
                          AND d.status = 'pending') AS pending_drafts,
                       (SELECT COUNT(*) FROM memories m WHERE m.author_user_id = u.id
                          AND m.created_at >= to_char((NOW() AT TIME ZONE 'UTC') - INTERVAL '1 day', 'YYYY-MM-DD"T"HH24:MI:SS')) AS writes_24h,
                       CASE WHEN u.token_expires_at IS NULL THEN NULL
                            ELSE CEIL(EXTRACT(EPOCH FROM (u.token_expires_at - NOW())) / 86400)::int END AS days_left
                  FROM users u
                  LEFT JOIN bot_profiles bp ON bp.user_id = u.id
                  LEFT JOIN users o ON o.id = bp.owner_user_id
                  LEFT JOIN teams t ON t.id = bp.team_id
                  {where}
                 ORDER BY LOWER(u.username)
                """,  # noqa: S608 - fixed clause, values are parameters
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for k in ("token_expires_at", "token_revoked_at", "token_rotated_at", "token_last_used_at", "pending_since"):
                d[k] = _iso(d.get(k))
            d["limits"] = normalize_limits(d.get("limits") or {})
            d["status"] = d.get("status") or "active"
            d["registered"] = d.get("owner_user_id") is not None or d.get("team") is not None
            d["expiring_soon"] = d["days_left"] is not None and d["days_left"] <= EXPIRY_WARN_DAYS
            out.append(d)
        return out

    def can_manage_bot(self, actor: User, bot_id: int) -> bool:
        if actor.is_service:
            return False
        if actor.is_org_admin:
            return True
        prof = self.get_bot_profile(bot_id)
        return bool(prof and prof.get("owner_user_id") == actor.id)

    def _require_bot(self, bot_id: int) -> User:
        bot = self.get_user_by_id(bot_id)
        if bot is None or not bot.is_service:
            raise KeyError(f"Bot {bot_id} not found")
        return bot

    def _ensure_profile(self, bot_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO bot_profiles (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING", (bot_id,)
            )
            conn.commit()

    def set_bot_status(self, bot_id: int, status: str, *, actor: User | None = None) -> None:
        if status not in ("active", "quarantined"):
            raise ValidationError("status must be active or quarantined")
        bot = self._require_bot(bot_id)
        if actor is not None and not self.can_manage_bot(actor, bot.id):
            raise ForbiddenError("Forbidden: only admins or the bot's responsible person")
        self._ensure_profile(bot.id)
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE bot_profiles SET status = %s, updated_at = NOW(),
                       quarantined_at = CASE WHEN %s = 'quarantined' THEN NOW() ELSE NULL END
                 WHERE user_id = %s
                """,
                (status, status, bot.id),
            )
            conn.commit()
        self.write_audit(action=f"bot.{'quarantine' if status == 'quarantined' else 'release'}",
                         user=actor, target_type="user", target_id=str(bot.id))

    def set_bot_limits(self, bot_id: int, limits: Any, *, actor: User | None = None) -> dict[str, Any]:
        bot = self._require_bot(bot_id)
        if actor is not None and not actor.is_org_admin:
            raise ForbiddenError("Forbidden: only admins change bot limits")
        lim = normalize_limits(limits)
        self._ensure_profile(bot.id)
        with self.connect() as conn:
            conn.execute("UPDATE bot_profiles SET limits = %s::jsonb, updated_at = NOW() WHERE user_id = %s",
                         (json.dumps(lim), bot.id))
            conn.commit()
        self.write_audit(action="bot.limits", user=actor, target_type="user", target_id=str(bot.id), detail=lim)
        return lim

    def is_quarantined(self, user_id: int) -> bool:
        try:
            with self.connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM bot_profiles WHERE user_id = %s AND status = 'quarantined'", (user_id,)
                ).fetchone()
        except psycopg.errors.UndefinedTable:
            return False
        return row is not None

    # --- overlap rotation ----------------------------------------------------

    def rotate_with_overlap(self, user_id: int, *, actor: User | None = None, label: str = "rotation") -> str:
        """Issue a pending second token. The current token keeps working for 72 h."""
        bot = self.get_user_by_id(user_id)
        if bot is None:
            raise KeyError(f"User {user_id} not found")
        if actor is not None and bot.is_service and not self.can_manage_bot(actor, bot.id):
            raise ForbiddenError("Forbidden: only admins or the bot's responsible person")
        token = secrets.token_urlsafe(32)
        from central_brain.db.users import _service_ttl_days

        days = _service_ttl_days() if bot.is_service else 365
        with self.connect() as conn:
            conn.execute(
                "UPDATE user_tokens SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL", (bot.id,)
            )
            conn.execute(
                """
                INSERT INTO user_tokens (user_id, token_hash, label, expires_at)
                VALUES (%s, %s, %s, NOW() + make_interval(days => %s))
                """,
                (bot.id, hash_token(token), (label or "rotation")[:80], days),
            )
            conn.commit()
        self.write_audit(action="token.rotate.overlap", user=actor, target_type="user", target_id=str(bot.id),
                         detail={"overlap_hours": ROTATION_OVERLAP_HOURS})
        return token

    def _promote_pending(self, conn: Any, row: Any, reason: str) -> None:
        conn.execute(
            """
            UPDATE users SET token_hash = %s, token_expires_at = %s, token_revoked_at = NULL,
                   token_rotated_at = NOW(), token_last_used_at = CASE WHEN %s = 'first_use' THEN NOW()
                   ELSE token_last_used_at END
             WHERE id = %s
            """,
            (row["token_hash"], row["expires_at"], reason, row["user_id"]),
        )
        conn.execute(
            "UPDATE user_tokens SET revoked_at = NOW(), last_used_at = CASE WHEN %s = 'first_use' THEN NOW() "
            "ELSE last_used_at END, label = label || ' (promoted)' WHERE id = %s",
            (reason, row["id"]),
        )

    def resolve_token(self, token: str) -> Optional[User]:
        """Token lookup with overlap rotation and quarantine. Fail-closed."""
        digest = hash_token(token.strip())
        user_row = None
        with self.connect() as conn:
            try:
                pending = conn.execute(
                    """
                    SELECT ut.* FROM user_tokens ut JOIN users u ON u.id = ut.user_id
                     WHERE ut.token_hash = %s AND ut.revoked_at IS NULL AND u.status = 'active'
                       AND (ut.expires_at IS NULL OR ut.expires_at > NOW())
                    """,
                    (digest,),
                ).fetchone()
            except psycopg.errors.UndefinedTable:
                conn.rollback()
                pending = None
            if pending is not None:
                self._promote_pending(conn, pending, "first_use")
                conn.commit()
                self.write_audit(action="token.rotate.promoted", target_type="user",
                                 target_id=str(pending["user_id"]), detail={"reason": "first_use"})
                user_row = conn.execute("SELECT * FROM users WHERE id = %s", (pending["user_id"],)).fetchone()
            else:
                user_row = conn.execute(
                    """
                    SELECT * FROM users
                    WHERE token_hash = %s AND status = 'active'
                      AND token_revoked_at IS NULL
                      AND (token_expires_at IS NULL OR token_expires_at > NOW())
                    """,
                    (digest,),
                ).fetchone()
                if user_row is None:
                    return None
                try:
                    stale = conn.execute(
                        """
                        SELECT * FROM user_tokens WHERE user_id = %s AND revoked_at IS NULL
                           AND created_at < NOW() - make_interval(hours => %s)
                           AND (expires_at IS NULL OR expires_at > NOW())
                        """,
                        (user_row["id"], ROTATION_OVERLAP_HOURS),
                    ).fetchone()
                except psycopg.errors.UndefinedTable:
                    conn.rollback()
                    stale = None
                if stale is not None:
                    # Overlap ended: the new token takes over, this old one stops now.
                    self._promote_pending(conn, stale, "overlap_end")
                    conn.commit()
                    self.write_audit(action="token.rotate.promoted", target_type="user",
                                     target_id=str(stale["user_id"]), detail={"reason": "overlap_end"})
                    return None
                try:
                    conn.execute(
                        "UPDATE users SET token_last_used_at = NOW() WHERE id = %s AND "
                        "(token_last_used_at IS NULL OR token_last_used_at < NOW() - INTERVAL '1 minute')",
                        (user_row["id"],),
                    )
                    conn.commit()
                except psycopg.errors.UndefinedColumn:
                    conn.rollback()
        if user_row is None:
            return None
        user = self._row_to_user(user_row)
        if user.is_service and self.is_quarantined(user.id):
            return None
        return user

    # --- write policy ----------------------------------------------------------

    def space_kind(self, project: str) -> str:
        p = self.get_project_by_name(project)
        return p.kind if p is not None else "client"

    def bot_must_draft(self, user: User | None, project: str) -> bool:
        if user is None or not user.is_service or not bot_draft_policy_enabled():
            return False
        return self.space_kind(project) in DRAFT_ONLY_KINDS

    def require_direct_write_allowed(self, user: User | None, project: str) -> None:
        if self.bot_must_draft(user, project):
            raise ForbiddenError(
                f"Bot writes to {self.space_kind(project)} space '{project}' go to review: "
                "use memory_save (it creates a draft for a human to confirm)"
            )

    def require_human_reviewer(self, user: User | None, project: str) -> None:
        if user is not None and user.is_service and self.space_kind(project) in DRAFT_ONLY_KINDS:
            raise ForbiddenError(
                f"Only people review drafts in {self.space_kind(project)} space '{project}'"
            )

    def check_draft_quota(self, user_id: int | None) -> None:
        if user_id is None:
            return
        user = self.get_user_by_id(int(user_id))
        if user is None or not user.is_service:
            return
        limit = int(self.bot_limits(user).get("drafts_per_day", DEFAULT_LIMITS["drafts_per_day"]))
        import time

        from central_brain.runtime.backend import get_runtime_store

        day = int(time.time() // 86400)
        count = get_runtime_store().incr(f"bot:drafts:{user.id}:{day}", ttl_sec=86400 + 60)
        if count > limit:
            raise ValidationError(f"Draft limit reached for this bot ({limit} per day)")

    def list_quarantined_bot_ids(self) -> list[int]:
        try:
            with self.connect() as conn:
                rows = conn.execute("SELECT user_id FROM bot_profiles WHERE status = 'quarantined'").fetchall()
        except psycopg.errors.UndefinedTable:
            return []
        return [int(r["user_id"]) for r in rows]

    def register_existing_bot(
        self, bot_id: int, *, owner_user_id: int, team: str = "", purpose: str = "",
        platform: str = "grok", default_project: str = "", actor: User | None = None,
    ) -> str:
        """Give an existing service user a profile, team and private space (no token change)."""
        bot = self._require_bot(bot_id)
        owner = self.get_user_by_id(owner_user_id)
        if owner is None or owner.is_service or owner.status != "active":
            raise ValidationError("The responsible person must be an active human user")
        team_row = self.get_team(team) if team else None
        if team and team_row is None:
            raise ValidationError(f"Team '{team}' not found")
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_profiles (user_id, team_id, owner_user_id, purpose, platform, default_project)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE SET team_id = EXCLUDED.team_id,
                    owner_user_id = EXCLUDED.owner_user_id, purpose = EXCLUDED.purpose,
                    platform = EXCLUDED.platform, default_project = EXCLUDED.default_project,
                    updated_at = NOW()
                """,
                (bot.id, team_row["id"] if team_row else None, owner.id, (purpose or "")[:500],
                 (platform or "grok")[:40], (default_project or "")[:100]),
            )
            conn.commit()
        if team_row:
            self.add_team_member(team_row["slug"], bot.id, "member")
        space = self.ensure_private_space(bot.id, owner.id, actor=actor)
        self.write_audit(action="bot.register", user=actor, target_type="user", target_id=str(bot.id),
                         detail={"team": team or None, "owner": owner.username, "space": space})
        return space

    def bot_tokens_expiring(self, days: int = EXPIRY_WARN_DAYS) -> int:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM users WHERE role = 'service' AND status = 'active'
                   AND token_revoked_at IS NULL AND token_expires_at IS NOT NULL
                   AND token_expires_at <= NOW() + make_interval(days => %s)
                """,
                (days,),
            ).fetchone()
        return int(row["n"] if row else 0)
