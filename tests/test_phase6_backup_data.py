"""Phase 6 /data backup helper against a fixture directory (never production ./data)."""

from __future__ import annotations

import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_backup_data_script_archives_fixture(tmp_path: Path) -> None:
    source = tmp_path / "fixture-data"
    source.mkdir()
    (source / "admin.token").write_text("fixture-token-not-real\n", encoding="utf-8")
    cache = source / ".fastembed"
    cache.mkdir()
    (cache / "marker").write_text("ok", encoding="utf-8")
    dest = tmp_path / "out" / "centralbrain-data-test.tar.gz"

    script_sh = ROOT / "scripts" / "backup-data.sh"
    if os_name_is_windows() or not _bash_available():
        script = ROOT / "scripts" / "backup-data.ps1"
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-File",
                str(script),
                "-Source",
                str(source),
                "-Dest",
                str(dest),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    else:
        proc = subprocess.run(
            ["bash", str(script_sh), "--source", str(source), "--dest", str(dest)],
            check=False,
            capture_output=True,
            text=True,
        )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert dest.exists() and dest.stat().st_size > 0
    with tarfile.open(dest, "r:gz") as tf:
        names = set(tf.getnames())
    assert any(n.endswith("admin.token") or n == "admin.token" or n.endswith("./admin.token") for n in names)
    assert any(".fastembed" in n or n.endswith("marker") for n in names)


def os_name_is_windows() -> bool:
    return sys.platform.startswith("win")


def _bash_available() -> bool:
    from shutil import which

    return which("bash") is not None
