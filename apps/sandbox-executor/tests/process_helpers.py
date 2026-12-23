from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path


@dataclass
class ProcessResult:
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


failed_suite_run = partial(subprocess.CompletedProcess, ("uv", "run", "task", "test"), 1, stderr="")


def checked_git(
    cwd: Path | str,
    *args: str,
    env: Mapping[str, str] | None = None,
    stdin: str | None = None,
    strip: bool = True,
) -> str:
    try:
        completed = subprocess.run(
            ["git", *args], cwd=cwd, env=env, input=stdin, check=True, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as error:
        error.add_note(error.stderr)
        raise
    return completed.stdout.strip() if strip else completed.stdout


def assert_log_lines(lines: Iterable[str], *present: str, absent: Sequence[str] = ()) -> None:
    assert present or absent, "name at least one expected or forbidden text"
    log = "\n".join(lines)
    missing = [text for text in present if text not in log]
    forbidden = [text for text in absent if text in log]
    assert not missing and not forbidden, f"missing {missing}, forbidden {forbidden} in log:\n{log}"


def write_json_lines(path: Path, rows: Iterable[object]) -> str:
    text = "".join(json.dumps(row) + "\n" for row in rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text
