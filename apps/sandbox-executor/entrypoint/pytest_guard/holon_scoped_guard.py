from __future__ import annotations

import fnmatch
import json
import os
import shlex
import sys
import time
from collections.abc import Iterable
from pathlib import Path

import pytest

GUARD_VARIABLE = "HOLON_SCOPED_TEST_GUARD"
GUARD_PLUGIN = "holon_scoped_guard"
PLUGINS_VARIABLE = "PYTEST_PLUGINS"
TARGETED_MODE = "targeted"
DEFAULT_TARGETED_COMMAND = "uv run pytest <paths>"
STARTED = "start"
ALLOWED = "allowed"
REFUSED = "refused"
COLLECT_ONLY = "collect_only"
_TARGETED_SUITE_RATIO = 0.85
_MAX_UNRECOMMENDED_NAMED_FILES = 100
_VALUELESS_PYTEST_FLAGS = frozenset({"-q", "-qq", "-v", "-vv", "-x", "-s", "--quiet", "--verbose", "--exitfirst"})
_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", ".pytest_cache", "node_modules", ".tox"})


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
    targeted = _targeted_settings()
    if targeted is not None:
        _judge_targeted_collection(config, paths, *targeted)
        return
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


def _has_explicit_args(config: pytest.Config) -> bool:
    args_source = getattr(config, "args_source", None)
    if args_source is not None:
        return args_source == pytest.Config.ArgsSource.ARGS
    return bool(config.args)


def _positional_args_narrow(config: pytest.Config, tree: Path) -> bool:
    if not _has_explicit_args(config):
        return bool((config.option.keyword or "").strip() or (config.option.markexpr or "").strip())
    roots = (tree, config.rootpath.resolve(), *_configured_test_roots(config))
    base_dir = Path(config.invocation_params.dir)
    saw_arg = False
    for raw_arg in config.args:
        path_part = str(raw_arg).split("::", 1)[0]
        if not path_part:
            continue
        saw_arg = True
        resolved = (base_dir / path_part).resolve()
        if any(resolved == root or resolved in root.parents for root in roots):
            return False
    return saw_arg


def _test_file_patterns(config: pytest.Config) -> tuple[str, ...]:
    raw_patterns = config.getini("python_files") or ()
    return tuple(str(pat) for pat in raw_patterns if str(pat).strip()) or ("test_*.py", "*_test.py")


def _all_positional_args_are_test_files(config: pytest.Config, tree: Path) -> bool:
    if not _has_explicit_args(config) or not config.args:
        return False
    patterns = _test_file_patterns(config)
    base_dir = Path(config.invocation_params.dir)
    for raw_arg in config.args:
        path_part = str(raw_arg).split("::", 1)[0]
        resolved = (base_dir / path_part).resolve()
        if not path_part or not resolved.is_file() or not resolved.is_relative_to(tree):
            return False
        if not any(fnmatch.fnmatch(resolved.name, pat) for pat in patterns):
            return False
    return True


def _positional_command_tokens(tokens: list[str]) -> list[str]:
    positional: list[str] = []
    value_expected = False
    for token in tokens:
        if token.startswith("-"):
            # why: the word after an option not known to stand alone is its value, so it is never read as a file
            value_expected = "=" not in token and token not in _VALUELESS_PYTEST_FLAGS
        elif value_expected:
            value_expected = False
        else:
            positional.append(token)
    return positional


def _recommended_test_files(command: str, tree: Path) -> set[str] | None:
    if not command.strip() or command == DEFAULT_TARGETED_COMMAND:
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        # why: a command that cannot be read recommends nothing, so no wide run is taken as recommended
        return set()
    named = (token.split("::", 1)[0] for token in _positional_command_tokens(tokens))
    files = _tree_files((tree / name for name in named if name.endswith(".py")), tree)
    return set(files) or None


def _wide_targeted_run_allowed(config: pytest.Config, files: list[str], tree: Path, command: str) -> bool:
    if not _all_positional_args_are_test_files(config, tree):
        return False
    # why: one named file can be the whole suite of a nested pytest root, and a file the plan adds is never recommended
    if len(files) == 1:
        return True
    recommended = _recommended_test_files(command, tree)
    if recommended is None:
        return len(files) <= _MAX_UNRECOMMENDED_NAMED_FILES
    return bool(files) and set(files) <= recommended


def _suite_test_files(config: pytest.Config, tree: Path) -> list[str]:
    roots = _configured_test_roots(config) or (config.rootpath.resolve(),)
    patterns = _test_file_patterns(config)
    found: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [name for name in dirnames if name not in _SKIP_DIRS and not name.startswith(".")]
            for filename in filenames:
                if any(fnmatch.fnmatch(filename, pat) for pat in patterns):
                    found.append(Path(dirpath) / filename)
    return _tree_files(found, tree)


def _judge_targeted_collection(
    config: pytest.Config, paths: Iterable[Path], tree: Path, command: str, record: Path | None
) -> None:
    files = _tree_files(paths, tree)
    if config.option.collectonly:
        if record is not None:
            _append_record(record, COLLECT_ONLY, files=files, count=len(files))
        return
    total = len(_suite_test_files(config, tree))
    wide = total > 0 and len(files) / total >= _TARGETED_SUITE_RATIO
    if wide and not _wide_targeted_run_allowed(config, files, tree, command):
        if record is not None:
            _append_record(record, REFUSED, files=files, count=len(files), total=total, command=command)
        pytest.exit(
            f"holon targeted tests: refusing wide pytest run ({len(files)} of {total} test files); "
            f"run only the targeted tests instead: {command}",
            returncode=pytest.ExitCode.USAGE_ERROR,
        )
    if record is not None:
        _append_record(record, ALLOWED, files=files, count=len(files), total=total)


def _judge_targeted_configure(config: pytest.Config, tree: Path, command: str, record: Path | None) -> None:
    if record is not None:
        _append_record(record, STARTED, argv=sys.argv, cwd=os.getcwd())
    if config.option.collectonly:
        return
    if _positional_args_narrow(config, tree):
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
        if config.pluginmanager.hasplugin("xdist"):
            config.pluginmanager.register(_XdistControllerGuard(config), "holon_scoped_guard_xdist")
        return
    settings = _guard_settings()
    if settings is None:
        return
    _append_record(settings[1], STARTED, argv=sys.argv, cwd=os.getcwd())
    if config.pluginmanager.hasplugin("xdist"):
        config.pluginmanager.register(_XdistControllerGuard(config), "holon_scoped_guard_xdist")


def _leave_guard_plugin_out_of_child_runs() -> None:
    plugins = [name for name in os.environ.get(PLUGINS_VARIABLE, "").split(",") if name.strip()]
    if GUARD_PLUGIN not in plugins:
        return
    if kept := [name for name in plugins if name != GUARD_PLUGIN]:
        os.environ[PLUGINS_VARIABLE] = ",".join(kept)
    else:
        del os.environ[PLUGINS_VARIABLE]


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    # why: judged before any fixture, because a suite may strip the guard variable from the environment of its tests,
    # why: and the child run such a test starts would then be unguarded.
    targeted = _targeted_settings()
    if targeted is None:
        return
    # why: a test may start a child pytest with a PYTHONPATH of its own, which could then not import this plugin.
    _leave_guard_plugin_out_of_child_runs()
    if item.get_closest_marker("stress") is None:
        return
    _, command, record = targeted
    if record is not None:
        _append_record(record, REFUSED, files=[item.nodeid], command=command)
    pytest.fail(
        f"holon targeted tests: refusing a test marked stress, which starts the whole suite; run only the targeted "
        f"tests instead: {command}",
        pytrace=False,
    )


def pytest_collection_finish(session: pytest.Session) -> None:
    if not _is_worker(session.config):
        _judge_run(session.config, (Path(item.path) for item in session.items))
