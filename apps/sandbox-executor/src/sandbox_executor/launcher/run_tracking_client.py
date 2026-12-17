from __future__ import annotations

import contextlib
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from typing import IO


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (OSError, ValueError):
        return False


def _feed_payload_then_close(stdin: IO[bytes], payload: bytes) -> None:
    # why: docker -i needs a readable end of input, not a closed fd, so the pipe is closed after the payload.
    with contextlib.suppress(BrokenPipeError, OSError):
        stdin.write(payload)
    with contextlib.suppress(OSError):
        stdin.close()


def _start_pipe_client(
    cmd: Sequence[str], env: Mapping[str, str] | None, own_group: bool, payload: bytes
) -> subprocess.Popen[bytes]:
    proc = subprocess.Popen(list(cmd), env=env, process_group=0 if own_group else None, stdin=subprocess.PIPE)
    # why: an explicit guard survives python -O, which strips bare asserts.
    if proc.stdin is None:
        raise RuntimeError("pipe client launched without a stdin pipe")
    threading.Thread(target=_feed_payload_then_close, args=(proc.stdin, payload), daemon=True).start()
    return proc


def _start_plain_client(cmd: Sequence[str], env: Mapping[str, str] | None, own_group: bool) -> subprocess.Popen[bytes]:
    # why: a non-TTY client that inherits the host stdin never sees EOF, so it outlives the container
    # why: and the wait loop falls into the entered state=removing grace window.
    stdin = None if _stdin_is_tty() else subprocess.DEVNULL
    return subprocess.Popen(list(cmd), env=env, process_group=0 if own_group else None, stdin=stdin)


def start_client(
    cmd: Sequence[str],
    env: Mapping[str, str] | None,
    own_group: bool,
    stdin_payload: bytes | None = None,
) -> subprocess.Popen[bytes]:
    if stdin_payload is not None:
        return _start_pipe_client(cmd, env, own_group, stdin_payload)
    return _start_plain_client(cmd, env, own_group)
