"""Phase 6 Compose safety: dev overlay, profiles, and no host 5432."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that understands Compose merge tags (!override, !reset)."""


def _compose_tag(loader: yaml.SafeLoader, node: yaml.Node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)  # type: ignore[arg-type]


_ComposeLoader.add_constructor("!override", _compose_tag)
_ComposeLoader.add_constructor("!reset", _compose_tag)


def _load(name: str) -> dict:
    text = (ROOT / name).read_text(encoding="utf-8")
    return yaml.load(text, Loader=_ComposeLoader)  # noqa: S506 - SafeLoader subclass


def test_dev_overlay_cannot_attach_to_live_ports_or_volumes() -> None:
    overlay = _load("docker-compose.dev.yml")
    assert overlay["name"] == "centralbrain-dev"
    app = overlay["services"]["app"]
    assert app["image"] == "centralbrain-app:dev"
    ports = app["ports"]
    assert ports == ["127.0.0.1:8766:8765"]
    volumes = app["volumes"]
    assert "./data-dev:/data" in volumes
    assert not any(v == "./data:/data" or v.startswith("./data:") for v in volumes)
    assert any(str(v).startswith("./central_brain:") for v in volumes)
    pgadmin_ports = overlay["services"]["pgadmin"]["ports"]
    assert pgadmin_ports == ["127.0.0.1:5051:80"]
    env = app.get("environment") or {}
    assert env.get("CENTRALBRAIN_COOKIE_SECURE") == "0"


def test_dev_overlay_effective_ports_do_not_include_live() -> None:
    """The merged config must not also publish the production 8765/5050 ports."""
    if shutil.which("docker") is None:
        pytest.skip("docker not available")
    proc = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.dev.yml",
         "config", "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        pytest.skip(f"docker compose config unavailable: {proc.stderr.strip()[:120]}")
    import json

    cfg = json.loads(proc.stdout)
    app_ports = {str(p.get("published")) for p in cfg["services"]["app"].get("ports", [])}
    pga_ports = {str(p.get("published")) for p in cfg["services"]["pgadmin"].get("ports", [])}
    assert app_ports == {"8766"}
    assert pga_ports == {"5051"}
    sources = {str(v.get("source", "")) for v in cfg["services"]["bootstrap"].get("volumes", [])}
    assert not any(s.rstrip("/\\").endswith(("CentralBrain/data", "CentralBrain\\data")) for s in sources)


def test_compose_files_never_publish_host_5432() -> None:
    for name in (
        "docker-compose.yml",
        "docker-compose.dev.yml",
        "docker-compose.test.yml",
        "docker-compose.host-pg-port.yml",
    ):
        data = _load(name)
        for svc_name, svc in (data.get("services") or {}).items():
            for port in svc.get("ports") or []:
                text = str(port)
                assert "5432" not in text.split(":")[0], f"{name} {svc_name} publishes host 5432: {text}"
                # published as host:container — refuse host-side 5432
                if isinstance(port, str):
                    host_side = port.rsplit(":", 1)[0]
                    assert not host_side.endswith("5432") or host_side.endswith("55432"), (
                        f"{name} {svc_name} host port 5432: {port}"
                    )


def test_test_compose_is_only_on_55432() -> None:
    data = _load("docker-compose.test.yml")
    assert data["name"] == "centralbrain-test"
    ports = data["services"]["postgres"]["ports"]
    assert ports == ["127.0.0.1:55432:5432"]


def test_base_compose_has_optional_ollama_and_tunnel_profiles() -> None:
    data = _load("docker-compose.yml")
    ollama = data["services"]["ollama"]
    assert "ollama" in ollama["profiles"]
    tunnel = data["services"]["cloudflared"]
    assert "tunnel" in tunnel["profiles"]
    assert "cloudflare" in tunnel["profiles"]
    cmd = tunnel.get("command") or []
    joined = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
    assert "http://app:8765" in joined
    # Token comes from env; the file must not hard-code one.
    raw = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "CLOUDFLARE_TUNNEL_TOKEN" in raw
    assert "TUNNEL_TOKEN:" in raw


def test_app_healthcheck_start_period_covers_first_boot() -> None:
    compose = _load("docker-compose.yml")
    period = str(compose["services"]["app"]["healthcheck"]["start_period"])
    # 180s (or 3m) covers a cold Fastembed download; warm boots are ~8-15s.
    assert period in {"180s", "3m", 180} or period.endswith("s") and int(period[:-1]) >= 180
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--start-period=180s" in dockerfile


def _compose_available() -> bool:
    return shutil.which("docker") is not None


@pytest.mark.skipif(not _compose_available(), reason="docker not on PATH")
def test_compose_config_validates_base_and_optional_profiles(tmp_path: Path) -> None:
    """Render compose config in a temp copy so the production .env is never used."""
    work = tmp_path / "compose"
    work.mkdir()
    (work / "docker-compose.yml").write_text(
        (ROOT / "docker-compose.yml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    (work / ".env.example").write_text(env_example, encoding="utf-8")
    # A dummy token for interpolation only. The tunnel service is not started.
    dummy_env = work / "dummy.env"
    dummy_env.write_text(
        "CLOUDFLARE_TUNNEL_TOKEN=validate-only-not-a-real-token\n"
        "POSTGRES_PASSWORD=change-me\n"
        "REDIS_PASSWORD=change-me-redis\n"
        "PGADMIN_DEFAULT_PASSWORD=change-me-pgadmin\n",
        encoding="utf-8",
    )
    rendered = work / "rendered.yml"
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(dummy_env),
            "-f",
            "docker-compose.yml",
            "--profile",
            "ollama",
            "--profile",
            "tunnel",
            "-p",
            "centralbrain-configcheck",
            "config",
        ],
        cwd=work,
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "CLOUDFLARE_TUNNEL_TOKEN": "validate-only-not-a-real-token"},
    )
    assert proc.returncode == 0, proc.stderr
    rendered.write_text(proc.stdout, encoding="utf-8")
    data = yaml.safe_load(proc.stdout)
    services = data["services"]
    assert "app" in services and "postgres" in services
    assert "ollama" in services and "cloudflared" in services
    # Postgres must not be published on the host in the rendered config.
    pg_ports = services["postgres"].get("ports") or []
    assert pg_ports == []
    # Do not start the tunnel. Config-only assertion: command points at the app.
    cmd = services["cloudflared"].get("command") or services["cloudflared"].get("entrypoint")
    joined = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
    assert "http://app:8765" in joined


@pytest.mark.skipif(not _compose_available(), reason="docker not on PATH")
def test_dev_overlay_compose_config_uses_dev_project(tmp_path: Path) -> None:
    work = tmp_path / "compose"
    work.mkdir()
    for name in ("docker-compose.yml", "docker-compose.dev.yml"):
        (work / name).write_text((ROOT / name).read_text(encoding="utf-8"), encoding="utf-8")
    dummy_env = work / "dummy.env"
    dummy_env.write_text(
        "POSTGRES_PASSWORD=change-me\nREDIS_PASSWORD=change-me-redis\nPGADMIN_DEFAULT_PASSWORD=change-me-pgadmin\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(dummy_env),
            "-f",
            "docker-compose.yml",
            "-f",
            "docker-compose.dev.yml",
            "config",
        ],
        cwd=work,
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    data = yaml.safe_load(proc.stdout)
    # Project name should be centralbrain-dev (from the overlay).
    name = data.get("name") or ""
    assert name == "centralbrain-dev"
    app = data["services"]["app"]
    image = app.get("image") or ""
    assert "centralbrain-app:dev" in image
    ports = app.get("ports") or []
    bits = []
    for p in ports:
        if isinstance(p, dict):
            bits.append(f"{p.get('published', '')}:{p.get('target', '')}")
        else:
            bits.append(str(p))
    rendered = " ".join(bits)
    assert "8766" in rendered
    assert "8765" in rendered
