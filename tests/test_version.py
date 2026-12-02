"""The published version lives in one place and stays in sync."""

from __future__ import annotations

import tomllib
from pathlib import Path

import central_brain

ROOT = Path(__file__).resolve().parents[1]


def test_package_version_matches_pyproject() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected = data["project"]["version"]
    assert central_brain.__version__ == expected
