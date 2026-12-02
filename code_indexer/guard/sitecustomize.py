"""Loaded into the Graphify subprocess via PYTHONPATH: blocks git subprocesses and all network access."""
import os
import socket
import subprocess

_LOG = os.environ.get("CB_INDEXER_GUARD_LOG", "")


def _log(msg: str) -> None:
    if _LOG:
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(f"{os.getpid()} {msg}\n")


_orig_popen = subprocess.Popen.__init__


def _popen(self, args, *a, **kw):  # type: ignore[no-untyped-def]
    cmd = args if isinstance(args, str) else " ".join(map(str, args))
    first = os.path.basename((cmd.split() or [""])[0]).lower()
    if first in ("git", "git.exe"):
        _log("BLOCKED_GIT")
        raise RuntimeError("centralbrain indexer guard: git is blocked")
    _log(f"SUBPROCESS {first}")
    return _orig_popen(self, args, *a, **kw)


subprocess.Popen.__init__ = _popen  # type: ignore[method-assign]
_orig_connect = socket.socket.connect


def _connect(self, addr):  # type: ignore[no-untyped-def]
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _log("BLOCKED_NET")
        raise OSError("centralbrain indexer guard: network is blocked")
    return _orig_connect(self, addr)


def _connect_ex(self, addr):  # type: ignore[no-untyped-def]
    _log("BLOCKED_NET")
    return 111


def _gai(*a, **k):  # type: ignore[no-untyped-def]
    _log("BLOCKED_DNS")
    raise OSError("centralbrain indexer guard: DNS is blocked")


socket.socket.connect = _connect  # type: ignore[method-assign]
socket.socket.connect_ex = _connect_ex  # type: ignore[method-assign]
socket.getaddrinfo = _gai
