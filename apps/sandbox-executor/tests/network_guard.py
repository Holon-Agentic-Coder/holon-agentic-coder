import ipaddress
import os
import re
import shlex
import socket
import subprocess
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

NETWORK_SUBCOMMANDS = frozenset({"fetch", "pull", "push", "ls-remote"})
_GLOBAL_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})
_SUBCOMMAND_VALUE_OPTIONS = frozenset(
    {"--receive-pack", "--exec", "--upload-pack", "-o", "--push-option", "--depth", "--deepen", "--shallow-since"}
    | {"--shallow-exclude", "--refmap", "-j", "--jobs", "--server-option", "--negotiation-tip"}
    | {"-s", "--strategy", "-X", "--strategy-option"}
)
_SCP_LIKE = re.compile(r"^(?:[\w.+-]+@)?[\w.-]+:(?!//)")
_REAL_POPEN = subprocess.Popen
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


class NetworkBlockedError(RuntimeError):
    pass


def _argv(args: Any, shell: bool) -> list[str]:
    if isinstance(args, (str, bytes, os.PathLike)):
        text = os.fsdecode(args)
        return shlex.split(text) if shell else [text]
    return [os.fsdecode(a) for a in args]


def split_git_argv(argv: Sequence[str]) -> tuple[str | None, list[str], str | None]:
    directory: str | None = None
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in _GLOBAL_VALUE_OPTIONS and i + 1 < len(argv):
            directory = argv[i + 1] if tok == "-C" else directory
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            return tok, list(argv[i + 1 :]), directory
    return None, [], directory


def remote_argument(subcommand: str, rest: Sequence[str]) -> str:
    skip = False
    for tok in rest:
        if skip:
            skip = False
        elif tok == "--":
            continue
        elif tok in _SUBCOMMAND_VALUE_OPTIONS:
            skip = True
        elif not tok.startswith("-"):
            return tok
    return "origin"


def is_local_url(url: str) -> bool:
    if url.startswith("file://"):
        return True
    if "://" in url:
        return is_loopback_host(urlsplit(url).hostname or "-")
    return url.startswith(("/", ".", "~")) or not _SCP_LIKE.match(url)


def _resolved_url(remote: str, directory: str | None, env: Any) -> str:
    if "/" in remote or ":" in remote or os.path.isdir(remote):
        return remote
    probe = _REAL_POPEN(
        ["git", "ls-remote", "--get-url", remote],
        cwd=directory,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    out, _ = probe.communicate()
    return out.strip() or remote if probe.returncode == 0 else remote


def git_network_violation(args: Any, shell: bool = False, cwd: Any = None, env: Any = None) -> str | None:
    try:
        argv = _argv(args, shell)
    except (TypeError, ValueError):
        return None
    if not argv or os.path.basename(argv[0]) != "git":
        return None
    subcommand, rest, directory = split_git_argv(argv)
    if subcommand not in NETWORK_SUBCOMMANDS:
        return None
    base = os.path.join(os.fsdecode(cwd), directory) if cwd and directory else directory or (cwd and os.fsdecode(cwd))
    url = _resolved_url(remote_argument(subcommand, rest), base or None, env)
    if is_local_url(url):
        return None
    return f"git {subcommand} against non-local remote {url!r}"


def is_loopback_host(host: Any) -> bool:
    if host in (None, "", b""):
        return True
    text = os.fsdecode(host).strip("[]").lower()
    if text in _LOOPBACK_NAMES:
        return True
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def guarded_popen(blocked: list[str]) -> type[subprocess.Popen]:  # type: ignore[type-arg]
    base = subprocess.Popen

    class _NetworkGuardedPopen(base):  # type: ignore[valid-type, misc]
        def __init__(self, args: Any, *a: Any, **kw: Any) -> None:
            shell = bool(kw.get("shell", a[7] if len(a) > 7 else False))
            violation = git_network_violation(args, shell=shell, cwd=kw.get("cwd"), env=kw.get("env"))
            if violation is not None:
                blocked.append(violation)
                raise NetworkBlockedError(f"Git network command blocked by the test suite: {violation}")
            super().__init__(args, *a, **kw)

    return _NetworkGuardedPopen


def guarded_socket_calls(blocked: list[str]) -> dict[str, Any]:
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def refuse(what: str) -> None:
        blocked.append(what)
        raise NetworkBlockedError(f"Network access blocked by the test suite: {what}")

    def check_connect(sock: socket.socket, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not is_loopback_host(address[0]):
            refuse(f"connect to {address!r}")

    def connect(self: socket.socket, address: Any) -> Any:
        check_connect(self, address)
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        check_connect(self, address)
        return real_connect_ex(self, address)

    def getaddrinfo(host: Any, *a: Any, **kw: Any) -> Any:
        if not is_loopback_host(host):
            refuse(f"name lookup of {host!r}")
        return real_getaddrinfo(host, *a, **kw)

    return {"socket.connect": connect, "socket.connect_ex": connect_ex, "getaddrinfo": getaddrinfo}
