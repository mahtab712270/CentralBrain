#!/usr/bin/env python3
"""One-shot migrate SQLite memory.db → PostgreSQL.

Usage:
  set
  python scripts/migrate_sqlite_to_postgres.py path/to/memory.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

# Allow importing project modules when run from repo root or scripts/
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psycopg
from central_brain.db.database import Database, default_database_url
from psycopg.rows import dict_row

TABLES_ORDER = [
    "users",
    "projects",
    "user_projects",
    "memories",
    "modules",
    "module_files",
]


def _sqlite_rows(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return list(conn.execute(f"SELECT * FROM {table}"))


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def migrate(sqlite_path: Path, dsn: str) -> None:
    if not sqlite_path.is_file():
        raise SystemExit(f"SQLite file not found: {sqlite_path}")

    print(f"Source: {sqlite_path}")
    print(f"Target: {dsn.split('@')[-1] if '@' in dsn else dsn}")

    # Ensure Postgres schema exists (no bootstrap admin — data may already have one)
    Database(dsn, bootstrap=False)

    src = sqlite3.connect(str(sqlite_path))
    src.row_factory = sqlite3.Row

    with psycopg.connect(dsn, row_factory=dict_row) as dst:
        with dst.transaction():
            # Clear existing data if re-running (FK order)
            for table in reversed(TABLES_ORDER):
                dst.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE")

            # users
            if _table_exists(src, "users"):
                for row in _sqlite_rows(src, "users"):
                    keys = row.keys()
                    dst.execute(
                        """
                        INSERT INTO users (
                          id, username, token_hash, role, status,
                          display_name, email, notes, created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            row["id"],
                            row["username"],
                            row["token_hash"],
                            row["role"],
                            row["status"],
                            row["display_name"] if "display_name" in keys else "",
                            row["email"] if "email" in keys else "",
                            row["notes"] if "notes" in keys else "",
                            row["created_at"],
                            row["updated_at"],
                        ),
                    )
                print(f"  users: {dst.execute('SELECT COUNT(*) AS c FROM users').fetchone()['c']}")

            # projects
            if _table_exists(src, "projects"):
                for row in _sqlite_rows(src, "projects"):
                    dst.execute(
                        """
                        INSERT INTO projects (
                          id, name, description, notes, created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            row["id"],
                            row["name"],
                            row["description"] or "",
                            row["notes"] or "",
                            row["created_at"],
                            row["updated_at"],
                        ),
                    )
                print(
                    f"  projects: {dst.execute('SELECT COUNT(*) AS c FROM projects').fetchone()['c']}"
                )

            # user_projects
            if _table_exists(src, "user_projects"):
                for row in _sqlite_rows(src, "user_projects"):
                    dst.execute(
                        """
                        INSERT INTO user_projects (user_id, project, created_at)
                        VALUES (%s, %s, %s)
                        ON CONFLICT DO NOTHING
                        """,
                        (row["user_id"], row["project"], row["created_at"]),
                    )
                print(
                    "  user_projects: "
                    f"{dst.execute('SELECT COUNT(*) AS c FROM user_projects').fetchone()['c']}"
                )

            # memories — insert without superseded_by first, then patch
            if _table_exists(src, "memories"):
                rows = _sqlite_rows(src, "memories")
                for row in rows:
                    dst.execute(
                        """
                        INSERT INTO memories (
                          id, project, category, content, importance, confidence,
                          source, status, created_at, updated_at, superseded_by
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL)
                        """,
                        (
                            row["id"],
                            row["project"],
                            row["category"],
                            row["content"],
                            row["importance"],
                            row["confidence"],
                            row["source"],
                            row["status"],
                            row["created_at"],
                            row["updated_at"],
                        ),
                    )
                for row in rows:
                    if row["superseded_by"] is not None:
                        dst.execute(
                            "UPDATE memories SET superseded_by = %s WHERE id = %s",
                            (row["superseded_by"], row["id"]),
                        )
                # Force search_vector refresh
                dst.execute(
                    """
                    UPDATE memories SET content = content
                    """
                )
                print(
                    f"  memories: {dst.execute('SELECT COUNT(*) AS c FROM memories').fetchone()['c']}"
                )

            # modules
            if _table_exists(src, "modules"):
                for row in _sqlite_rows(src, "modules"):
                    keys = row.keys()
                    dst.execute(
                        """
                        INSERT INTO modules (
                          id, project, slug, title, description, category, stack,
                          version, incorporate_notes, status, search_text,
                          created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            row["id"],
                            row["project"],
                            row["slug"],
                            row["title"],
                            row["description"] or "",
                            row["category"],
                            row["stack"],
                            row["version"] if "version" in keys else "1.0.0",
                            row["incorporate_notes"] if "incorporate_notes" in keys else "",
                            row["status"] if "status" in keys else "active",
                            row["search_text"] if "search_text" in keys else "",
                            row["created_at"],
                            row["updated_at"],
                        ),
                    )
                dst.execute("UPDATE modules SET title = title")
                print(
                    f"  modules: {dst.execute('SELECT COUNT(*) AS c FROM modules').fetchone()['c']}"
                )

            # module_files
            if _table_exists(src, "module_files"):
                for row in _sqlite_rows(src, "module_files"):
                    dst.execute(
                        """
                        INSERT INTO module_files (
                          id, module_id, path, kind, content, created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            row["id"],
                            row["module_id"],
                            row["path"],
                            row["kind"],
                            row["content"],
                            row["created_at"],
                            row["updated_at"],
                        ),
                    )
                print(
                    "  module_files: "
                    f"{dst.execute('SELECT COUNT(*) AS c FROM module_files').fetchone()['c']}"
                )

            # Fix sequences
            for table in ("users", "projects", "memories", "modules", "module_files"):
                dst.execute(
                    f"""
                    SELECT setval(
                      pg_get_serial_sequence('{table}', 'id'),
                      COALESCE((SELECT MAX(id) FROM {table}), 1),
                      true
                    )
                    """
                )

    src.close()
    print("Migration complete.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "sqlite_path",
        nargs="?",
        default="memory.db",
        help="Path to SQLite memory.db",
    )
    parser.add_argument(
        "--dsn",
        default="",
        help="Postgres URL (default: CENTRALBRAIN_DATABASE_URL)",
    )
    args = parser.parse_args()
    dsn = (args.dsn or "").strip() or default_database_url()
    # When migrating from host against Docker Postgres published port, rewrite host
    migrate(Path(args.sqlite_path), dsn)


if __name__ == "__main__":
    main()
