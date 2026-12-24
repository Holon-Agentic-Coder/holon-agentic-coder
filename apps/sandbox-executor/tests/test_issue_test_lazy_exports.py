from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from sandbox_executor.issue_scope import InferredFile
from sandbox_executor.issue_test_imports import ReachedModules, modules_reached_by_test_file
from sandbox_executor.issue_test_scope import scoped_test_files

from tests.test_issue_test_scope import _write_files

REPO_ROOT = Path(__file__).resolve().parents[3]
_OWNER = "project/src/pkg/owner.py"
_PACKAGE_INIT = "project/src/pkg/__init__.py"
_LAZY_EXPORTS = "project/src/pkg/lazy_exports.json"
_TEST = "project/tests/test_thing.py"
_THING_MAP = json.dumps({"pkg.owner": ["thing"]})
_LAZY_INIT = "from .lazy import __getattr__ as __getattr__\n"
_SOURCES = {
    _OWNER: "def thing(): ...\n",
    "project/src/pkg/lazy.py": "def __getattr__(name): ...\n\n\ndef resolve(name): ...\n",
    _TEST: "from pkg import thing\n",
}
_ONLY_THE_PACKAGE = ReachedModules(directly=frozenset({"pkg"}), indirectly=frozenset())
_OWNER_BEHIND_THE_PACKAGE = ReachedModules(directly=frozenset({"pkg"}), indirectly=frozenset({"pkg.owner"}))
_NESTING_PAST_THE_RECURSION_LIMIT = sys.getrecursionlimit() + 100


def _reached(worktree: Path, files: Mapping[str, str], tracked_only: tuple[str, ...] = ()) -> ReachedModules:
    _write_files(worktree, files)
    tracked = [*files, *tracked_only]
    return modules_reached_by_test_file([_TEST], tracked, str(worktree))[_TEST]


def _lazy_files(package_init: str = _LAZY_INIT, lazy_exports: str = _THING_MAP) -> dict[str, str]:
    return {**_SOURCES, _PACKAGE_INIT: package_init, _LAZY_EXPORTS: lazy_exports}


@pytest.mark.parametrize(
    "package_init",
    [
        pytest.param(_LAZY_INIT, id="relative-import-with-alias"),
        pytest.param("from pkg.lazy import __getattr__\n", id="absolute-import"),
        pytest.param("def __getattr__(name):\n    raise AttributeError(name)\n", id="definition"),
        pytest.param("from pkg import lazy\n\n__getattr__ = lazy.resolve\n", id="assignment"),
        pytest.param("from pkg import lazy\n\n__getattr__: object = lazy.resolve\n", id="annotated-assignment"),
    ],
)
def test_a_name_in_the_lazy_map_of_a_package_binding_getattr_reaches_its_owner_indirectly(
    tmp_path: Path, package_init: str
) -> None:
    assert _reached(tmp_path, _lazy_files(package_init)) == _OWNER_BEHIND_THE_PACKAGE


def test_a_lazy_export_of_an_inner_package_chains_through_an_outer_re_export(tmp_path: Path) -> None:
    files = {
        **_SOURCES,
        _PACKAGE_INIT: "from pkg.inner import thing\n",
        "project/src/pkg/inner/__init__.py": _LAZY_INIT,
        "project/src/pkg/inner/owner.py": "def thing(): ...\n",
        "project/src/pkg/inner/lazy_exports.json": json.dumps({"pkg.inner.owner": ["thing"]}),
    }
    assert _reached(tmp_path, files) == ReachedModules(
        directly=frozenset({"pkg"}), indirectly=frozenset({"pkg.inner", "pkg.inner.owner"})
    )


def test_a_lazy_export_whose_owner_re_exports_explicitly_reaches_the_final_module(tmp_path: Path) -> None:
    files = {
        **_lazy_files(lazy_exports=json.dumps({"pkg.facade": ["thing"]})),
        "project/src/pkg/facade/__init__.py": "from pkg.owner import thing\n",
    }
    assert _reached(tmp_path, files) == ReachedModules(
        directly=frozenset({"pkg"}), indirectly=frozenset({"pkg.facade", "pkg.owner"})
    )


@pytest.mark.parametrize(
    "package_init",
    [
        pytest.param("VALUE = 1\n", id="no-getattr"),
        pytest.param("def load():\n    def __getattr__(name): ...\n", id="inside-a-function"),
        pytest.param("class Loader:\n    def __getattr__(self, name): ...\n", id="inside-a-class"),
    ],
)
def test_a_lazy_map_beside_a_package_that_binds_no_module_level_getattr_is_ignored(
    tmp_path: Path, package_init: str
) -> None:
    assert _reached(tmp_path, _lazy_files(package_init)) == _ONLY_THE_PACKAGE


def test_an_untracked_lazy_map_is_not_read(tmp_path: Path) -> None:
    _write_files(tmp_path, {_LAZY_EXPORTS: _THING_MAP})
    assert _reached(tmp_path, {**_SOURCES, _PACKAGE_INIT: _LAZY_INIT}) == _ONLY_THE_PACKAGE


def test_a_tracked_lazy_map_missing_on_disk_adds_nothing(tmp_path: Path) -> None:
    files = {**_SOURCES, _PACKAGE_INIT: _LAZY_INIT}
    assert _reached(tmp_path, files, tracked_only=(_LAZY_EXPORTS,)) == _ONLY_THE_PACKAGE


def test_a_tracked_symlink_to_a_lazy_map_outside_the_worktree_is_not_read(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    _write_files(tmp_path, {"outside/lazy_exports.json": _THING_MAP})
    _write_files(worktree, {**_SOURCES, _PACKAGE_INIT: _LAZY_INIT})
    (worktree / _LAZY_EXPORTS).symlink_to(tmp_path / "outside" / "lazy_exports.json")
    assert _reached(worktree, {**_SOURCES, _PACKAGE_INIT: _LAZY_INIT}, (_LAZY_EXPORTS,)) == _ONLY_THE_PACKAGE


@pytest.mark.parametrize(
    "lazy_exports",
    [
        pytest.param("{not json", id="unparsable"),
        pytest.param('["pkg.owner"]', id="top-level-list"),
        pytest.param("null", id="null"),
        pytest.param('{"pkg.owner": "thing"}', id="string-instead-of-list"),
        pytest.param('{"pkg.owner": ["thing", 1]}', id="list-holding-a-non-string"),
        pytest.param('{"pkg.owner": ["thing"], "pkg.other": {"thing": 1}}', id="partly-malformed"),
        pytest.param(
            '{"pkg.owner": ' + "[" * _NESTING_PAST_THE_RECURSION_LIMIT + "]" * _NESTING_PAST_THE_RECURSION_LIMIT + "}",
            id="nesting-past-the-recursion-limit",
        ),
    ],
)
def test_a_differently_shaped_lazy_map_adds_nothing_and_raises_nothing(tmp_path: Path, lazy_exports: str) -> None:
    assert _reached(tmp_path, _lazy_files(lazy_exports=lazy_exports)) == _ONLY_THE_PACKAGE


def test_a_lazy_map_that_is_no_utf8_adds_nothing_and_raises_nothing(tmp_path: Path) -> None:
    (tmp_path / _LAZY_EXPORTS).parent.mkdir(parents=True)
    (tmp_path / _LAZY_EXPORTS).write_bytes(b'{"pkg.owner": ["thing\xff"]}')
    files = {**_SOURCES, _PACKAGE_INIT: _LAZY_INIT}
    assert _reached(tmp_path, files, tracked_only=(_LAZY_EXPORTS,)) == _ONLY_THE_PACKAGE


def test_a_named_owner_scopes_the_test_importing_its_lazy_export_and_no_new_test_file(tmp_path: Path) -> None:
    files = _lazy_files()
    _write_files(tmp_path, files)
    named = [InferredFile(_OWNER, f"named in the issue text as {_OWNER}")]
    assert scoped_test_files(named, ["Tests cover the owner"], list(files), str(tmp_path)) == [
        InferredFile(_TEST, "tracked test file that imports pkg.owner")
    ]


_APP = "apps/sandbox-executor/"
_FLOW_SOURCE = f"{_APP}src/sandbox_executor/flow"
_FLOW_TESTS = f"{_APP}tests/flow"
_FLOW_MODULE_TESTS = {
    "plan_refresh": f"{_FLOW_TESTS}/test_plan_refresh.py",
    "target_sync_record": f"{_FLOW_TESTS}/test_end_of_flow_sync.py",
    "ledger_warning": f"{_FLOW_TESTS}/test_pipeline.py",
}


def test_the_lazily_exported_flow_modules_resolve_to_their_existing_tests_in_this_repository() -> None:
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
    tracked = [path for path in listed.stdout.split("\0") if path]
    named = [InferredFile(f"{_FLOW_SOURCE}/{module}.py", "named in the issue text") for module in _FLOW_MODULE_TESTS]
    scoped = scoped_test_files(named, ["Tests cover the three flow modules"], tracked, str(REPO_ROOT))
    reasons_by_test = {entry.path: entry.reason for entry in scoped}
    for module, test in _FLOW_MODULE_TESTS.items():
        assert reasons_by_test.get(test) == f"tracked test file that imports sandbox_executor.flow.{module}"
    assert not any(entry.marked_new for entry in scoped)
