from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from collections.abc import Generator
from datetime import UTC, datetime
from typing import Any, TextIO, cast

from sandbox_executor import flow_run_rows
from sandbox_executor.flow_authorisation import AUTHORISATION_RECORD_ATTRIBUTE
from sandbox_executor.flow_watchdog import common_git_dir

LOG_DIRECTORY_NAME = "holon-flow-logs"
_UNEXPECTED_FAILURE_EXIT_CODE = 1


class _TeeStream:
    def __init__(self, original: TextIO, log_file: TextIO) -> None:
        self._original = original
        self._log_file = log_file

    def write(self, data: str) -> int:
        written = self._original.write(data)
        with contextlib.suppress(OSError, ValueError):
            self._log_file.write(data)
            self._log_file.flush()
        return written

    def flush(self) -> None:
        self._original.flush()
        with contextlib.suppress(OSError, ValueError):
            self._log_file.flush()

    def detach(self) -> TextIO:
        return self._original

    def __getattr__(self, name: str) -> Any:
        # why: copy and pickle probe a tee before __init__ sets _original, and that lookup would recurse into this hook
        if name == "_original":
            raise AttributeError(name)
        return getattr(self._original, name)


def _utc_stamp() -> str:
    return f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"


def resolve_flow_log_directory(args: argparse.Namespace) -> str | None:
    explicit_directory = getattr(args, "flow_log_dir", None)
    if explicit_directory:
        return str(explicit_directory)
    worktree = getattr(args, "target_worktree", None) or "."
    common_directory = common_git_dir(worktree)
    if common_directory is None:
        return None
    return os.path.join(common_directory, LOG_DIRECTORY_NAME)


def resolve_flow_run_slug(args: argparse.Namespace) -> str | None:
    intent_slug = _read_json_field(getattr(args, "intent_file", None), "slug")
    if intent_slug:
        return intent_slug
    checkpoint_slug = _read_json_field(getattr(args, "checkpoint", None), "intent_slug")
    if checkpoint_slug:
        return checkpoint_slug
    return _read_nested_intent_slug(getattr(args, "checkpoint", None))


def resume_kind_for(args: argparse.Namespace) -> str:
    if getattr(args, "from_stage", None) or getattr(args, "checkpoint", None):
        return "RESUME"
    return "LAUNCH"


@contextlib.contextmanager
def recording_flow_run(args: argparse.Namespace, argv: list[str] | None) -> Generator[None]:
    # why: a detaching parent only spawns the child, which records the real run, so recording it adds a phantom attempt
    if getattr(args, "command", None) != "flow" or getattr(args, "detach", False):
        yield
        return
    slug = resolve_flow_run_slug(args)
    log_directory = resolve_flow_log_directory(args)
    if not slug or not log_directory:
        yield
        return
    started_at = _utc_stamp()
    log_path = os.path.join(log_directory, f"{slug}.log")
    _append_launch_block(log_path, slug, argv if argv is not None else list(sys.argv), resume_kind_for(args))
    original_streams = (sys.stdout, sys.stderr)
    log_file: TextIO | None = None
    exit_code = 0
    try:
        log_file = _open_run_log(log_path)
        if log_file is not None:
            sys.stdout, sys.stderr = (_tee_unless_logged(stream, log_file) for stream in original_streams)
        yield
    except SystemExit as stop:
        exit_code = _exit_code_from_system_exit(stop.code)
        raise
    finally:
        # why: recording failures must never fail a flow run or eat its output, so each recording step swallows errors.
        if sys.exc_info()[0] is not None and not isinstance(sys.exc_info()[1], SystemExit):
            exit_code = _UNEXPECTED_FAILURE_EXIT_CODE
        sys.stdout, sys.stderr = original_streams
        _flush_streams(original_streams)
        _append_end_line_and_close(log_file, exit_code)
        _record_flow_run_attempt(
            slug, log_directory, started_at, exit_code, getattr(args, AUTHORISATION_RECORD_ATTRIBUTE, None)
        )


def _tee_unless_logged(stream: TextIO, log_file: TextIO) -> TextIO:
    # why: a detached child's fd 1/2 already append to the slug log, so teeing them too would log every line twice
    if _writes_to_same_file(stream, log_file):
        _line_buffer(stream)
        return stream
    return cast(TextIO, _TeeStream(stream, log_file))


def _line_buffer(stream: TextIO) -> None:
    # why: a file-backed stdout is block-buffered, so flow lines would lag and land after grandchild output
    with contextlib.suppress(AttributeError, OSError, ValueError):
        cast(Any, stream).reconfigure(line_buffering=True)


def _writes_to_same_file(stream: TextIO, log_file: TextIO) -> bool:
    try:
        return os.path.samestat(os.fstat(stream.fileno()), os.fstat(log_file.fileno()))
    except (AttributeError, OSError, ValueError):
        return False


def _flush_streams(streams: tuple[TextIO, ...]) -> None:
    # why: untee'd streams buffer straight into the log, so they must land before the END line
    for stream in streams:
        with contextlib.suppress(OSError, ValueError):
            stream.flush()


def _read_json_field(path: Any, field: str) -> str | None:
    data = _read_json(path)
    if data is None:
        return None
    value = data.get(field)
    if not value:
        return None
    return str(value)


def _read_nested_intent_slug(path: Any) -> str | None:
    data = _read_json(path)
    if data is None:
        return None
    intent = data.get("intent")
    if not isinstance(intent, dict):
        return None
    value = intent.get("slug")
    if not value:
        return None
    return str(value)


def _read_json(path: Any) -> dict[str, Any] | None:
    if not path or not isinstance(path, str):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _append_launch_block(log_path: str, slug: str, argv: list[str], resume_kind: str) -> None:
    header = f"[{_utc_stamp()}] {resume_kind} slug={slug} pid={os.getpid()} argv={argv!r}\n"
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(header)


def _open_run_log(log_path: str) -> TextIO | None:
    try:
        return open(log_path, "a", encoding="utf-8")
    except OSError:
        return None


def _append_end_line_and_close(log_file: TextIO | None, exit_code: int) -> None:
    if log_file is None:
        return
    with contextlib.suppress(OSError, ValueError):
        end_line = f"[{_utc_stamp()}] END exit_code={exit_code}\n"
        log_file.write(end_line)
        log_file.flush()
        log_file.close()


def _record_flow_run_attempt(
    slug: str, log_directory: str, started_at: str, exit_code: int, authorisation: dict[str, Any] | None
) -> None:
    # why: a flow run must never fail because recording failed, so the row append swallows every error.
    attempt = flow_run_rows.RunAttempt(
        slug=slug,
        pid=os.getpid(),
        started_at=started_at,
        ended_at=_utc_stamp(),
        exit_code=exit_code,
        authorisation=authorisation,
    )
    with contextlib.suppress(OSError):
        flow_run_rows.append_run_row(log_directory, attempt)


def _exit_code_from_system_exit(code: Any) -> int:
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return _UNEXPECTED_FAILURE_EXIT_CODE
