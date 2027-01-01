from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path

from sandbox_executor import config_env
from sandbox_executor.exit_errors import CliRefusal

_UTF8_BOM = "\ufeff"
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_FORBIDDEN_CHARS = ("\n", "\r", "\x00")


def _format_entry(key: str, value: str, target: Path) -> str:
    reason = config_env.accept_key(key)
    if reason is not None:
        raise CliRefusal(f"Error: cannot write {key} to {target}: {reason}.")
    if any(ch in value for ch in _FORBIDDEN_CHARS):
        raise CliRefusal(f"Error: value for {key} contains an unsupported line break or null character.")
    if "'" in value and '"' in value:
        raise CliRefusal(f"Error: value for {key} cannot contain both single and double quotes.")
    if value and not any(ch.isspace() for ch in value) and not any(ch in value for ch in ("#", "'", '"')):
        return f"{key}={value}"
    if '"' in value:
        return f"{key}='{value}'"
    return f'{key}="{value}"'


def _line_key(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith("export "):
        return None
    key, sep, _ = stripped.partition("=")
    key = key.strip()
    if not sep or not _KEY_RE.match(key):
        return None
    return key


def _merge_lines(existing_text: str, formatted: Mapping[str, str]) -> str:
    lines = existing_text.removeprefix(_UTF8_BOM).splitlines() if existing_text else []
    last_occurrence: dict[str, int] = {}
    for index, line in enumerate(lines):
        key = _line_key(line)
        if key is not None and key in formatted:
            last_occurrence[key] = index
    for key, entry in formatted.items():
        if key in last_occurrence:
            lines[last_occurrence[key]] = entry
        else:
            lines.append(entry)
    return "\n".join(lines) + "\n"


def _read_existing(target: Path) -> str:
    try:
        return target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        raise CliRefusal(f"Error: cannot read {target}: {exc}") from exc


def _write_atomic(target: Path, content: str) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".env.", suffix=".tmp")
    except OSError as exc:
        raise CliRefusal(f"Error: cannot prepare {target}: {exc}") from exc

    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise CliRefusal(f"Error: cannot write {target}: {exc}") from exc
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise


def update_user_env_file(updates: Mapping[str, str], path: Path | None = None) -> Path:
    target = config_env.user_env_path() if path is None else path
    if not updates:
        return target
    formatted = {key: _format_entry(key, value, target) for key, value in updates.items()}
    existing_text = _read_existing(target)
    rendered = _merge_lines(existing_text, formatted)
    _write_atomic(target, rendered)
    return target
