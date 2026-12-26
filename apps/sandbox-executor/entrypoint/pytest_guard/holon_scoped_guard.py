from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterable
from pathlib import Path

import pytest

GUARD_VARIABLE = "HOLON_SCOPED_TEST_GUARD"
TARGETED_MODE = "targeted"
DEFAULT_TARGETED_COMMAND = "uv run pytest <paths>"
STARTED = "start"
ALLOWED = "allowed"
REFUSED = "refused"
COLLECT_ONLY = "collect_only"


def _raw_settings() -> dict[str, object] | None:
    try:
        settings = json.loads(os.environ.get(GUARD_VARIABLE, ""))
    except (ValueError, TypeError):
        return None
    return settings if isinstance(settings, dict) else None


def _guard_settings() -> tuple[int, Path, Path] | None:
    settings = _raw_settings()
    if settings is None or settings.get("mode") == TARGETED_MODE:
        return None
    try:
        limit, record, tree = settings["limit"], settings["record"], settings["tree"]
    except KeyError:
        return None
    paths_given = isinstance(record, str) and isinstance(tree, str)
    if isinstance(limit, bool) or not isinstance(limit, int) or not paths_given:
        return None
    return limit, Path(record), Path(tree).resolve()


def _targeted_settings() -> tuple[Path, str, Path | None] | None:
    settings = _raw_settings()
    if settings is None or settings.get("mode") != TARGETED_MODE:
        return None
    tree = settings.get("tree")
    if not isinstance(tree, str) or not tree:
        return None
    raw_command = settings.get("command")
    command = raw_command if isinstance(raw_command, str) and raw_command.strip() else DEFAULT_TARGETED_COMMAND
    raw_record = settings.get("record")
    record = Path(raw_record) if isinstance(raw_record, str) and raw_record else None
    return Path(tree).resolve(), command, record


def _append_record(record: Path, event: str, **details: object) -> None:
    entry = {"event": event, "pid": os.getpid(), "time": time.time(), **details}
    try:
        with record.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
    except OSError as error:
        print(f"holon scoped review: the guard record could not be written: {error}", file=sys.stderr)


def _earlier_allowed_files(record: Path) -> set[str]:
    try:
        lines = record.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    files: set[str] = set()
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("event") == ALLOWED and isinstance(entry.get("files"), list):
            files.update(str(name) for name in entry["files"])
    return files


def _tree_files(paths: Iterable[Path], tree: Path) -> list[str]:
    files = set()
    for path in paths:
        resolved = path.resolve()
        if resolved.is_relative_to(tree):
            files.add(resolved.relative_to(tree).as_posix())
    return sorted(files)


def _judge_run(config: pytest.Config, paths: Iterable[Path]) -> None:
    settings = _guard_settings()
    if settings is None:
        return
    limit, record, tree = settings
    files = _tree_files(paths, tree)
    if config.option.collectonly:
        _append_record(record, COLLECT_ONLY, files=files, count=len(files))
        return
    total = len(_earlier_allowed_files(record) | set(files))
    if total > limit:
        _append_record(record, REFUSED, files=files, count=total, limit=limit)
        pytest.exit(
            f"holon scoped review: this run would take the turn to {total} distinct test files, over the limit of "
            f"{limit}; name the test files, or select with -k or -m",
            returncode=pytest.ExitCode.USAGE_ERROR,
        )
    _append_record(record, ALLOWED, files=files, count=total, limit=limit)


def _is_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


# why: under pytest-xdist the controller collects nothing and the workers only see their own share of the turn, so the
# why: controller judges the first worker's collection before the scheduler hands out any test.
class _XdistControllerGuard:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.judged = False

    def pytest_xdist_node_collection_finished(self, node: object, ids: list[str]) -> None:
        if self.judged:
            return
        self.judged = True
        root = self.config.rootpath
        _judge_run(self.config, (root / nodeid.split("::", 1)[0] for nodeid in ids))


def _configured_test_roots(config: pytest.Config) -> tuple[Path, ...]:
    raw_paths = config.getini("testpaths") or ()
    return tuple((config.rootpath / str(path)).resolve() for path in raw_paths if str(path).strip())


def _narrows_targeted_scope(config: pytest.Config, tree: Path) -> bool:
    if (config.option.keyword or "").strip():
        return True
    configured_roots = _configured_test_roots(config)
    rootpath = config.rootpath.resolve()
    base_dir = Path(config.invocation_params.dir)
    for raw_arg in config.args:
        path_part = str(raw_arg).split("::", 1)[0]
        if not path_part:
            continue
        resolved = (base_dir / path_part).resolve()
        if resolved.is_file() or path_part.endswith(".py"):
            return True
        if configured_roots:
            if any(root in resolved.parents for root in configured_roots):
                return True
        elif rootpath in resolved.parents and resolved != tree:
            return True
    return False


def _judge_targeted_configure(config: pytest.Config, tree: Path, command: str, record: Path | None) -> None:
    if record is not None:
        _append_record(record, STARTED, argv=sys.argv, cwd=os.getcwd())
    if config.option.collectonly:
        if record is not None:
            _append_record(record, COLLECT_ONLY, argv=sys.argv)
        return
    if _narrows_targeted_scope(config, tree):
        if record is not None:
            _append_record(record, ALLOWED, argv=sys.argv)
        return
    if record is not None:
        _append_record(record, REFUSED, argv=sys.argv, command=command)
    pytest.exit(
        f"holon targeted tests: refusing unscoped full-suite pytest run; run only the targeted tests instead: "
        f"{command}",
        returncode=pytest.ExitCode.USAGE_ERROR,
    )


def pytest_configure(config: pytest.Config) -> None:
    if _is_worker(config):
        return
    targeted = _targeted_settings()
    if targeted is not None:
        _judge_targeted_configure(config, *targeted)
        return
    settings = _guard_settings()
    if settings is None:
        return
    _append_record(settings[1], STARTED, argv=sys.argv, cwd=os.getcwd())
    if config.pluginmanager.hasplugin("xdist"):
        config.pluginmanager.register(_XdistControllerGuard(config), "holon_scoped_guard_xdist")


def pytest_collection_finish(session: pytest.Session) -> None:
    if not _is_worker(session.config):
        _judge_run(session.config, (Path(item.path) for item in session.items))
