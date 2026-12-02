"""Test DSN helpers never fall back to host port 5432."""

from __future__ import annotations

import pytest

from tests.conftest import _refuse_host_5432, _test_dsn


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://centralbrain:change-me@127.0.0.1:5432/centralbrain_test",
        "postgresql://centralbrain:change-me@localhost:5432/x",
        "postgresql://centralbrain:change-me@127.0.0.1/x",
        "postgresql://centralbrain:change-me@[::1]:5432/x",
        "postgresql://centralbrain:change-me@0.0.0.0:5432/x",
    ],
)
def test_refuse_host_5432(url: str) -> None:
    with pytest.raises(RuntimeError, match="5432"):
        _refuse_host_5432(url)


def test_allows_test_compose_port() -> None:
    url = "postgresql://centralbrain:change-me@127.0.0.1:55432/centralbrain_test"
    assert _refuse_host_5432(url) == url


def test_default_dsn_uses_55432(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CENTRALBRAIN_TEST_DATABASE_URL", raising=False)
    dsn = _test_dsn()
    assert "127.0.0.1:55432" in dsn
    assert ":5432" not in dsn
