"""Admin CLI for roles and memberships (Phase 8).

    python -m central_brain.admin users list
    python -m central_brain.admin users set-role <username> <super_admin|admin|user|service>
    python -m central_brain.admin projects grant <username> <project> <viewer|editor|admin>
    python -m central_brain.admin projects revoke <username> <project>
    python -m central_brain.admin projects members <project>
    python -m central_brain.admin tokens rotate <username> --out <file> [--force]
    python -m central_brain.admin rbac check <username> <permission> [project]
    python -m central_brain.admin rbac matrix
    python -m central_brain.admin rbac mode
    python -m central_brain.admin eval status
    python -m central_brain.admin eval run-weekly
    python -m central_brain.admin eval add-unknown <project> "<question>" [--tag t]

Token values are written only to the ``--out`` file (mode 0600); they are
never printed. The CLI acts as the system (audit entries carry no actor
unless the target user is the one acting). Run it inside the app container:
``docker compose -p centralbrain exec app python -m central_brain.admin ...``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from central_brain import rbac

_SCOPE_ALIASES = {
    "viewer": "read",
    "read": "read",
    "editor": "write",
    "write": "write",
    "admin": "admin",
    "project_admin": "admin",
    "project-admin": "admin",
}


def _db() -> Any:
    from central_brain.db.database import Database

    return Database(bootstrap=False)


def _user(db: Any, username: str) -> Any:
    user = db.get_user_by_username(username)
    if user is None:
        raise SystemExit(f"User '{username}' not found")
    return user


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


def cmd_users_list(args: argparse.Namespace) -> int:
    db = _db()
    rows = []
    for u in db.list_users():
        scopes = db.user_project_scopes(int(u["id"]))
        rows.append(
            {
                "id": u["id"],
                "username": u["username"],
                "role": u["role"],
                "status": u["status"],
                "projects": {p: rbac.PROJECT_ROLE_LABELS.get(s, s) for p, s in scopes.items()},
            }
        )
    _print(rows)
    return 0


def cmd_users_set_role(args: argparse.Namespace) -> int:
    db = _db()
    target = _user(db, args.username)
    updated = db.set_user_role(target.id, args.role)
    _print({"username": updated.username, "role": updated.role})
    return 0


def _scope(raw: str) -> str:
    key = (raw or "").strip().lower()
    if key not in _SCOPE_ALIASES:
        raise SystemExit("project role must be viewer, editor, or admin")
    return _SCOPE_ALIASES[key]


def cmd_projects_grant(args: argparse.Namespace) -> int:
    db = _db()
    target = _user(db, args.username)
    db.assign_project(target.id, args.project, _scope(args.role))
    _print({"username": target.username, "project": args.project,
            "project_role": db.user_project_scopes(target.id).get(args.project)})
    return 0


def cmd_projects_revoke(args: argparse.Namespace) -> int:
    db = _db()
    target = _user(db, args.username)
    db.unassign_project(target.id, args.project)
    _print({"username": target.username, "project": args.project, "removed": True})
    return 0


def cmd_projects_members(args: argparse.Namespace) -> int:
    db = _db()
    _print(db.list_project_members(args.project))
    return 0


def cmd_tokens_rotate(args: argparse.Namespace) -> int:
    out = Path(args.out)
    if out.exists() and not args.force:
        raise SystemExit(f"{out} exists; pass --force to overwrite")
    db = _db()
    target = _user(db, args.username)
    token = db.regenerate_token(target.id)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    try:
        os.chmod(out, 0o600)
    except OSError:
        pass
    _print({"username": target.username, "token_file": str(out)})
    return 0


def cmd_teams_list(args: argparse.Namespace) -> int:
    from central_brain.db.teams import teams_enabled

    db = _db()
    _print({"teams_enabled": teams_enabled(), "teams": db.list_teams(), "grants": db.list_team_grants()})
    return 0


def cmd_teams_seed(args: argparse.Namespace) -> int:
    db = _db()
    _print(db.seed_default_spaces(client_project=args.client_project))
    return 0


def cmd_teams_add(args: argparse.Namespace) -> int:
    db = _db()
    target = _user(db, args.username)
    db.add_team_member(args.team, target.id, args.team_role)
    _print({"team": args.team, "username": target.username, "team_role": args.team_role})
    return 0


def cmd_teams_remove(args: argparse.Namespace) -> int:
    db = _db()
    target = _user(db, args.username)
    db.remove_team_member(args.team, target.id)
    _print({"team": args.team, "username": target.username, "removed": True})
    return 0


def cmd_teams_grant(args: argparse.Namespace) -> int:
    db = _db()
    db.set_team_grant(args.team, args.project, args.scope, args.lead_scope or None)
    _print({"team": args.team, "project": args.project, "scope": args.scope, "lead_scope": args.lead_scope})
    return 0


def cmd_spaces_private(args: argparse.Namespace) -> int:
    db = _db()
    bot = _user(db, args.bot)
    owner = _user(db, args.owner)
    _print({"space": db.ensure_private_space(bot.id, owner.id), "bot": bot.username, "owner": owner.username})
    return 0


def cmd_rbac_check(args: argparse.Namespace) -> int:
    db = _db()
    user = _user(db, args.username)
    try:
        perm = rbac.Permission(args.permission)
    except ValueError:
        raise SystemExit(f"Unknown permission '{args.permission}'") from None
    result: dict[str, Any] = {"username": user.username, "role": user.role, "permission": perm.value}
    if perm in rbac.PROJECT_SCOPE and args.project:
        granted = db.project_scope(user, args.project)
        needed = rbac.PROJECT_SCOPE[perm]
        from central_brain.models import scope_covers

        result.update(
            project=args.project,
            project_role=granted,
            needed=needed,
            allowed=bool(granted and scope_covers(granted, needed)),
        )
    else:
        result["allowed"] = rbac.has_global(user, perm)
    _print(result)
    return 0 if result["allowed"] else 1


def cmd_rbac_matrix(args: argparse.Namespace) -> int:
    _print(rbac.describe_matrix())
    return 0


def cmd_rbac_mode(args: argparse.Namespace) -> int:
    _print({"mode": rbac.mode()})
    return 0


def cmd_eval_status(args: argparse.Namespace) -> int:
    from central_brain.runtime.eval_schedule import status

    _print(status(_db()))
    return 0


def cmd_eval_run_weekly(args: argparse.Namespace) -> int:
    from central_brain.runtime.eval_schedule import run_weekly

    state = run_weekly(_db(), trigger="cli")
    _print(state.get("results", {}))
    bad = [p for p, r in (state.get("results") or {}).items() if r.get("regression") or r.get("error")]
    return 1 if bad else 0


def cmd_eval_add_unknown(args: argparse.Namespace) -> int:
    db = _db()
    text = " ".join((args.question or "").split())
    existing = {q["question"].strip().lower() for q in db.list_eval_questions(args.project)}
    if text.lower() in existing:
        _print({"skipped": "already present", "question": text})
        return 0
    tags = sorted({"golden", "negative", *(args.tag or [])})
    q = db.save_eval_question(args.project, text, expect_unknown=True, tags=tags)
    _print({"added": q["id"], "question": q["question"], "tags": q["tags"]})
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m central_brain.admin")
    sub = p.add_subparsers(dest="group", required=True)

    users = sub.add_parser("users").add_subparsers(dest="cmd", required=True)
    users.add_parser("list").set_defaults(fn=cmd_users_list)
    sr = users.add_parser("set-role")
    sr.add_argument("username")
    sr.add_argument("role", choices=list(rbac.GLOBAL_ROLES))
    sr.set_defaults(fn=cmd_users_set_role)

    projects = sub.add_parser("projects").add_subparsers(dest="cmd", required=True)
    g = projects.add_parser("grant")
    g.add_argument("username")
    g.add_argument("project")
    g.add_argument("role")
    g.set_defaults(fn=cmd_projects_grant)
    r = projects.add_parser("revoke")
    r.add_argument("username")
    r.add_argument("project")
    r.set_defaults(fn=cmd_projects_revoke)
    m = projects.add_parser("members")
    m.add_argument("project")
    m.set_defaults(fn=cmd_projects_members)

    tokens = sub.add_parser("tokens").add_subparsers(dest="cmd", required=True)
    t = tokens.add_parser("rotate")
    t.add_argument("username")
    t.add_argument("--out", required=True)
    t.add_argument("--force", action="store_true")
    t.set_defaults(fn=cmd_tokens_rotate)

    tm = sub.add_parser("teams").add_subparsers(dest="cmd", required=True)
    tm.add_parser("list").set_defaults(fn=cmd_teams_list)
    sd = tm.add_parser("seed")
    sd.add_argument("--client-project", default="Acme")
    sd.set_defaults(fn=cmd_teams_seed)
    ta = tm.add_parser("add")
    ta.add_argument("team")
    ta.add_argument("username")
    ta.add_argument("--team-role", default="member", choices=["member", "lead"])
    ta.set_defaults(fn=cmd_teams_add)
    tr = tm.add_parser("remove")
    tr.add_argument("team")
    tr.add_argument("username")
    tr.set_defaults(fn=cmd_teams_remove)
    tg = tm.add_parser("grant")
    tg.add_argument("team")
    tg.add_argument("project")
    tg.add_argument("--scope", default="read", choices=["read", "write", "admin"])
    tg.add_argument("--lead-scope", default="", choices=["", "read", "write", "admin"])
    tg.set_defaults(fn=cmd_teams_grant)

    sp = sub.add_parser("spaces").add_subparsers(dest="cmd", required=True)
    pv = sp.add_parser("private")
    pv.add_argument("--bot", required=True)
    pv.add_argument("--owner", required=True)
    pv.set_defaults(fn=cmd_spaces_private)

    rb = sub.add_parser("rbac").add_subparsers(dest="cmd", required=True)
    c = rb.add_parser("check")
    c.add_argument("username")
    c.add_argument("permission")
    c.add_argument("project", nargs="?", default="")
    c.set_defaults(fn=cmd_rbac_check)
    rb.add_parser("matrix").set_defaults(fn=cmd_rbac_matrix)
    rb.add_parser("mode").set_defaults(fn=cmd_rbac_mode)

    ev = sub.add_parser("eval").add_subparsers(dest="cmd", required=True)
    ev.add_parser("status").set_defaults(fn=cmd_eval_status)
    ev.add_parser("run-weekly").set_defaults(fn=cmd_eval_run_weekly)
    au = ev.add_parser("add-unknown")
    au.add_argument("project")
    au.add_argument("question")
    au.add_argument("--tag", action="append", default=[])
    au.set_defaults(fn=cmd_eval_add_unknown)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except (ValueError, KeyError, PermissionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
