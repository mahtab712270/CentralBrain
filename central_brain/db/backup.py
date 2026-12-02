"""pg_dump / pg_restore helpers. Never target host port 5432."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlparse

from central_brain.db.migrate import refuse_host_5432


class BackupError(RuntimeError):
    pass


def _url_parts(url: str) -> dict[str, str]:
    parsed = urlparse(url)
    return {
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "host": parsed.hostname or "127.0.0.1",
        "port": str(parsed.port or 5432),
        "dbname": (parsed.path or "").lstrip("/") or "centralbrain",
    }


def _run(cmd: list[str], *, env: dict[str, str] | None = None) -> None:
    result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise BackupError(f"{cmd[0]} failed ({result.returncode}): {detail}")


def _docker_exec(container: str, args: list[str], *, env: dict[str, str] | None = None) -> None:
    cmd = ["docker", "exec"]
    if env:
        for key, value in env.items():
            cmd.extend(["-e", f"{key}={value}"])
    cmd.append(container)
    cmd.extend(args)
    _run(cmd)


def backup_database(
    url: str,
    dest: str | Path,
    *,
    docker_container: str | None = None,
) -> Path:
    """Write a custom-format ``pg_dump -Fc`` of *url* to *dest*."""
    refuse_host_5432(url)
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    parts = _url_parts(url)
    env = {"PGPASSWORD": parts["password"]}
    if docker_container:
        remote = "/tmp/centralbrain-backup.dmp"
        _docker_exec(
            docker_container,
            [
                "pg_dump",
                "-Fc",
                "-U",
                parts["user"],
                "-d",
                parts["dbname"],
                "-f",
                remote,
            ],
            env=env,
        )
        _run(["docker", "cp", f"{docker_container}:{remote}", str(dest_path)])
        _docker_exec(docker_container, ["rm", "-f", remote])
    else:
        exe = shutil.which("pg_dump")
        if not exe:
            raise BackupError("pg_dump not found on PATH; pass docker_container=...")
        _run(
            [
                exe,
                "-Fc",
                "-h",
                parts["host"],
                "-p",
                parts["port"],
                "-U",
                parts["user"],
                "-d",
                parts["dbname"],
                "-f",
                str(dest_path),
            ],
            env={**os.environ, **env},
        )
    if not dest_path.is_file() or dest_path.stat().st_size < 8:
        raise BackupError(f"dump was not written: {dest_path}")
    return dest_path


def restore_database(
    url: str,
    source: str | Path,
    *,
    docker_container: str | None = None,
    clean: bool = True,
) -> None:
    """Restore a custom-format dump into *url* (database must already exist)."""
    refuse_host_5432(url)
    source_path = Path(source)
    if not source_path.is_file():
        raise BackupError(f"dump not found: {source_path}")
    parts = _url_parts(url)
    env = {"PGPASSWORD": parts["password"]}
    extra = ["--no-owner", "--no-acl"]
    if clean:
        extra.extend(["--clean", "--if-exists"])
    if docker_container:
        remote = "/tmp/centralbrain-restore.dmp"
        _run(["docker", "cp", str(source_path), f"{docker_container}:{remote}"])
        cmd = [
            "pg_restore",
            "-U",
            parts["user"],
            "-d",
            parts["dbname"],
            *extra,
            remote,
        ]
        _docker_exec(docker_container, cmd, env=env)
        _docker_exec(docker_container, ["rm", "-f", remote])
    else:
        exe = shutil.which("pg_restore")
        if not exe:
            raise BackupError("pg_restore not found on PATH; pass docker_container=...")
        _run(
            [
                exe,
                "-h",
                parts["host"],
                "-p",
                parts["port"],
                "-U",
                parts["user"],
                "-d",
                parts["dbname"],
                *extra,
                str(source_path),
            ],
            env={**os.environ, **env},
        )


def verify_custom_dump(path: str | Path) -> None:
    data = Path(path).read_bytes()[:5]
    if data != b"PGDMP":
        raise BackupError(f"{path} is not a custom-format pg_dump (missing PGDMP magic)")
