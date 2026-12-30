from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sandbox_executor.review_full_suite_command import FULL_SUITE, acting_segments, kind_of_test_run, runs_full_suite
from sandbox_executor.turn_supervision import build_turn_env

# why: 78 recorded review turns touched 1 distinct test file at the median, 5 at the 95th percentile and 14 at most,
# why: while this repository holds 876 test files, so 20 leaves room for a real check and stops a whole-suite run.
SCOPED_TEST_FILE_LIMIT = 20
GUARD_PLUGIN_DIR = "/opt/holon/pytest_guard"
GUARD_PLUGIN = "holon_scoped_guard"
GUARD_VARIABLE = "HOLON_SCOPED_TEST_GUARD"
GUARDED_VARIABLES = ("PYTEST_PLUGINS", GUARD_VARIABLE)
TARGETED_MODE = "targeted"
DEFAULT_TARGETED_COMMAND = "uv run pytest <paths>"
TARGETED_EXECUTE_TESTS_FLAG = "--targeted-execute-tests"
TARGETED_REVIEW_TESTS_FLAG = "--targeted-review-tests"
_TARGETED_CLI_FLAGS = frozenset({TARGETED_EXECUTE_TESTS_FLAG, TARGETED_REVIEW_TESTS_FLAG})
RECORD_NAME = "record.jsonl"
BEYOND_LIMIT = f"ran beyond the limit of {SCOPED_TEST_FILE_LIMIT} test files"
REMOVED_GUARD = "removed the test guard"
REFUSED_WIDE_RUN = "guard refused a wide run"
GUARD_NOT_ACTIVE = "guard not active"
PLAIN_FULL_SUITE_SEEN = "plain full-suite command seen"
_ALLOWED = "allowed"
_REFUSED = "refused"
_DISABLED_PLUGIN = f"no:{GUARD_PLUGIN}"
_CLEARING_OPTIONS = frozenset({"-i", "-", "--ignore-environment"})


@dataclass(frozen=True)
class GuardJudgement:
    reason: str | None = None
    subject: str = ""
    flags: tuple[str, ...] = ()


def _guard_env(
    payload: Mapping[str, Any], *, base: Mapping[str, str] | None = None, plugin_dir: str | None = None
) -> dict[str, str] | None:
    directory = plugin_dir or GUARD_PLUGIN_DIR
    if not os.path.isfile(os.path.join(directory, f"{GUARD_PLUGIN}.py")):
        return None
    source = build_turn_env() if base is None else base
    env = dict(source)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (directory, source.get("PYTHONPATH", ""))))
    plugins = [name for name in source.get("PYTEST_PLUGINS", "").split(",") if name.strip()]
    env["PYTEST_PLUGINS"] = ",".join(plugins if GUARD_PLUGIN in plugins else [*plugins, GUARD_PLUGIN])
    env[GUARD_VARIABLE] = json.dumps(dict(payload))
    return env


def scoped_turn_env(
    tree: str, record_path: str, *, base: Mapping[str, str], plugin_dir: str | None = None
) -> dict[str, str] | None:
    payload = {"limit": SCOPED_TEST_FILE_LIMIT, "record": record_path, "tree": tree}
    return _guard_env(payload, base=base, plugin_dir=plugin_dir)


def targeted_turn_env(
    tree: str,
    *,
    base: Mapping[str, str] | None = None,
    targeted_command: str = "",
    plugin_dir: str | None = None,
    record_path: str | None = None,
) -> dict[str, str] | None:
    payload: dict[str, Any] = {
        "mode": TARGETED_MODE,
        "tree": tree,
        "command": targeted_command or DEFAULT_TARGETED_COMMAND,
    }
    if record_path:
        payload["record"] = record_path
    return _guard_env(payload, base=base, plugin_dir=plugin_dir)


def default_targeted_turn_env(
    cwd: str | None,
    *,
    base: Mapping[str, str] | None = None,
    argv: Sequence[str] | None = None,
    plugin_dir: str | None = None,
) -> dict[str, str] | None:
    args = sys.argv if argv is None else argv
    if not cwd or not any(flag in args for flag in _TARGETED_CLI_FLAGS):
        return None
    return targeted_turn_env(cwd, base=base, plugin_dir=plugin_dir)


# why: the record lives outside the reviewer's scratch directory and is found again when the turn is judged.
def guard_record_path(scratch: str) -> str:
    key = hashlib.sha256(os.path.realpath(scratch).encode("utf-8", "surrogatepass")).hexdigest()[:24]
    return os.path.join(tempfile.gettempdir(), "holon-scoped-guard", key, RECORD_NAME)


def fresh_guard_record(scratch: str) -> str:
    record = Path(guard_record_path(scratch))
    record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record.unlink(missing_ok=True)
    return str(record)


def read_guard_record(path: str) -> tuple[dict[str, Any], ...]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()
    return tuple(entry for entry in map(_parsed, lines) if isinstance(entry, dict))


def _parsed(line: str) -> Any:
    try:
        return json.loads(line)
    except ValueError:
        return None


def _removes_guard(words: Sequence[str]) -> bool:
    if words[0] == "unset" and any(name in GUARDED_VARIABLES for name in words[1:]):
        return True
    if any(word.partition("=")[0] in GUARDED_VARIABLES and "=" in word for word in words):
        return True
    if any(_DISABLED_PLUGIN in word for word in words):
        return True
    clears = any(word in _CLEARING_OPTIONS or word.startswith(("-u", "--unset")) for word in words[1:])
    return words[0] == "env" and clears and kind_of_test_run(words) is not None


def judge_scoped_turn(commands: Sequence[str], records: Sequence[Mapping[str, Any]]) -> GuardJudgement:
    acting = [(command, acting_segments(command)) for command in commands]
    removal = next((command for command, segments in acting if any(map(_removes_guard, segments))), None)
    if removal is not None:
        return GuardJudgement(REMOVED_GUARD, removal)
    beyond = _allowed_files(records)
    if len(beyond) > SCOPED_TEST_FILE_LIMIT:
        return GuardJudgement(BEYOND_LIMIT, f"{len(beyond)} distinct test files")
    plain = [command for command, segments in acting if any(map(runs_full_suite, segments))]
    if not records:
        return _judged_without_record(acting, plain)
    flags = ((REFUSED_WIDE_RUN,) if any(entry.get("event") == _REFUSED for entry in records) else ()) + (
        (PLAIN_FULL_SUITE_SEEN,) if plain else ()
    )
    return GuardJudgement(flags=flags)


# why: a runner that does not pass the environment on leaves no record, so a missing guard never blocks a review alone.
def _judged_without_record(acting: Sequence[tuple[str, list[list[str]]]], plain: Sequence[str]) -> GuardJudgement:
    if not any(kind_of_test_run(words) is not None for _, segments in acting for words in segments):
        return GuardJudgement()
    if not plain:
        return GuardJudgement(flags=(GUARD_NOT_ACTIVE,))
    more = f" (and {len(plain) - 1} more)" if len(plain) > 1 else ""
    return GuardJudgement(FULL_SUITE, f"{plain[0]}{more}", (GUARD_NOT_ACTIVE,))


def _allowed_files(records: Sequence[Mapping[str, Any]]) -> set[str]:
    files: set[str] = set()
    for entry in records:
        listed = entry.get("files")
        if entry.get("event") == _ALLOWED and isinstance(listed, list):
            files.update(str(name) for name in listed)
    return files
