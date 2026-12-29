from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from sandbox_executor.issue_test_imports import ReachedModules, modules_reached_by_test_file

from tests.test_issue_test_scope import _write_files

_COVERED = "project/src/pkg/covered.py"
_OTHER = "project/src/pkg/other.py"
_PACKAGE_INIT = "project/src/pkg/__init__.py"
_TEST = "project/tests/test_thing.py"
_SOURCES = {_COVERED: "def thing(): ...\n", _OTHER: "def unrelated(): ...\n"}
_RE_EXPORT = "from .covered import thing\n"
_IMPORT_FROM_PACKAGE = "from pkg import thing\n"
_ONLY_THE_PACKAGE = ReachedModules(directly=frozenset({"pkg"}), indirectly=frozenset())
_NESTING_PAST_THE_RECURSION_LIMIT = sys.getrecursionlimit() + 100
_DEEP_EXPRESSION = " + ".join(["1"] * _NESTING_PAST_THE_RECURSION_LIMIT)
_DEEP_ELIF_CHAIN = "if FLAG == 0:\n    pass\n" + "".join(
    f"elif FLAG == {number}:\n    pass\n" for number in range(1, _NESTING_PAST_THE_RECURSION_LIMIT)
)


def _reached(worktree: Path, files: Mapping[str, str], test_file: str = _TEST) -> ReachedModules:
    _write_files(worktree, files)
    reached_by_test_file = modules_reached_by_test_file([test_file], list(files), str(worktree))
    return reached_by_test_file[test_file]


def _reached_through_package(worktree: Path, package_init: str, test: str) -> ReachedModules:
    files = {**_SOURCES, _PACKAGE_INIT: package_init, _TEST: test}
    return _reached(worktree, files)


@pytest.mark.parametrize(
    "test",
    [
        "import pkg.covered\n",
        "import pkg.covered as covered_module\n",
        "from pkg import covered\n",
        "from pkg.covered import thing\n",
    ],
)
def test_each_direct_import_form_reaches_the_module_directly_and_nothing_indirectly(tmp_path: Path, test: str) -> None:
    assert _reached_through_package(tmp_path, "", test) == ReachedModules(frozenset({"pkg.covered"}), frozenset())


@pytest.mark.parametrize(
    ("package_init", "test"),
    [
        pytest.param("from pkg.covered import thing\n", _IMPORT_FROM_PACKAGE, id="absolute"),
        pytest.param(_RE_EXPORT, _IMPORT_FROM_PACKAGE, id="relative"),
        pytest.param("from .covered import thing as renamed\n", "from pkg import renamed\n", id="alias-in-package"),
        pytest.param(_RE_EXPORT, "from pkg import thing as local_thing\n", id="alias-in-test"),
        pytest.param("from . import covered as covered_module\n", "from pkg import covered_module\n", id="sub-module"),
        pytest.param(f"import sys\n\nif sys.platform:\n    {_RE_EXPORT}", _IMPORT_FROM_PACKAGE, id="if-block"),
        pytest.param(
            f"try:\n    {_RE_EXPORT}except ImportError:\n    thing = None\n", _IMPORT_FROM_PACKAGE, id="try-block"
        ),
        pytest.param(
            f"try:\n    import speedups\nexcept ImportError:\n    {_RE_EXPORT}",
            _IMPORT_FROM_PACKAGE,
            id="except-handler",
        ),
        pytest.param(
            f"import sys\n\nmatch sys.platform:\n    case _:\n        {_RE_EXPORT}",
            _IMPORT_FROM_PACKAGE,
            id="match-case",
        ),
        pytest.param(f"{_RE_EXPORT}TOTAL = {_DEEP_EXPRESSION}\n", _IMPORT_FROM_PACKAGE, id="beside-a-deep-expression"),
        pytest.param(
            f"FLAG = 0\n{_DEEP_ELIF_CHAIN}else:\n    {_RE_EXPORT}", _IMPORT_FROM_PACKAGE, id="end-of-a-deep-elif-chain"
        ),
        pytest.param(
            "from .other import unrelated\nfrom .covered import first, thing, last\n",
            "from pkg import last, thing\n",
            id="one-of-many-names",
        ),
    ],
)
def test_a_name_the_package_re_exports_from_the_module_reaches_it_indirectly(
    tmp_path: Path, package_init: str, test: str
) -> None:
    reached = _reached_through_package(tmp_path, package_init, test)
    assert reached == ReachedModules(directly=frozenset({"pkg"}), indirectly=frozenset({"pkg.covered"}))


def test_a_two_level_chain_reaches_the_inner_package_and_the_module_behind_it(tmp_path: Path) -> None:
    files = {
        "project/src/outer/__init__.py": "from outer.inner import thing\n",
        "project/src/outer/inner/__init__.py": "from .deep import thing\n",
        "project/src/outer/inner/deep.py": "def thing(): ...\n",
        _TEST: "from outer import thing\n",
    }
    assert _reached(tmp_path, files) == ReachedModules(
        directly=frozenset({"outer"}), indirectly=frozenset({"outer.inner", "outer.inner.deep"})
    )


@pytest.mark.parametrize(
    "test",
    [
        pytest.param("from pkg import unrelated\n", id="unrelated-name"),
        pytest.param("from pkg import missing\n", id="missing-name"),
        pytest.param("from pkg import *\n", id="star-import"),
        pytest.param("import pkg\n", id="plain-package"),
        pytest.param("import pkg.other\n", id="other-sub-module"),
    ],
)
def test_an_import_of_anything_else_from_the_package_does_not_reach_the_module(tmp_path: Path, test: str) -> None:
    reached = _reached_through_package(tmp_path, f"from .other import unrelated\n{_RE_EXPORT}", test)
    assert "pkg.covered" not in reached.directly | reached.indirectly


def test_a_cycle_between_two_packages_ends_and_reaches_each_package_once(tmp_path: Path) -> None:
    files = {
        "project/src/first/__init__.py": "from second import thing\n",
        "project/src/second/__init__.py": "from first import thing\n",
        _TEST: "from first import thing\n",
    }
    assert _reached(tmp_path, files) == ReachedModules(directly=frozenset({"first"}), indirectly=frozenset({"second"}))


@pytest.mark.parametrize("package_init", ["from pkg import thing\n", "from . import thing\n"])
def test_a_package_that_re_exports_from_itself_ends(tmp_path: Path, package_init: str) -> None:
    assert _reached_through_package(tmp_path, package_init, _IMPORT_FROM_PACKAGE) == _ONLY_THE_PACKAGE


@pytest.mark.parametrize(
    "package_init",
    [
        pytest.param("from .covered import *\n", id="star-re-export"),
        pytest.param(f"def load():\n    {_RE_EXPORT}    return thing\n", id="function-body"),
        pytest.param(f"async def load():\n    {_RE_EXPORT}    return thing\n", id="async-function-body"),
        pytest.param(f"class Namespace:\n    {_RE_EXPORT}", id="class-body"),
        pytest.param(f"{_RE_EXPORT}def (:\n", id="syntax-error"),
        pytest.param("from ..pkg.covered import thing\n", id="above-the-top-package"),
    ],
)
def test_a_form_that_is_no_module_level_re_export_of_a_name_is_not_followed(tmp_path: Path, package_init: str) -> None:
    assert _reached_through_package(tmp_path, package_init, _IMPORT_FROM_PACKAGE) == _ONLY_THE_PACKAGE


@pytest.mark.parametrize(
    "test",
    [
        pytest.param('import importlib\n\nMODULE = importlib.import_module("pkg.covered")\n', id="importlib-attribute"),
        pytest.param("from importlib import import_module\n\nMODULE = import_module('pkg.covered')\n", id="bare-name"),
        pytest.param(
            'import importlib\n\n\ndef test_thing():\n    assert importlib.import_module("pkg.covered")\n',
            id="inside-a-test-function",
        ),
    ],
)
def test_a_literal_import_module_call_reaches_the_module_indirectly(tmp_path: Path, test: str) -> None:
    reached = _reached_through_package(tmp_path, "", test)
    assert reached == ReachedModules(directly=frozenset({"importlib"}), indirectly=frozenset({"pkg.covered"}))


@pytest.mark.parametrize(
    "call",
    [
        pytest.param('NAME = "pkg.covered"\nimportlib.import_module(NAME)\n', id="variable"),
        pytest.param('SUFFIX = "covered"\nimportlib.import_module(f"pkg.{SUFFIX}")\n', id="f-string"),
        pytest.param('importlib.import_module(name="pkg.covered")\n', id="keyword-argument"),
        pytest.param('importlib.import_module(".covered", "pkg")\n', id="relative-literal"),
        pytest.param('importlib.import_module(b"pkg.covered")\n', id="bytes-literal"),
        pytest.param('loader = object()\nloader.import_module("pkg.covered")\n', id="another-object"),
        pytest.param('importlib.util.import_module("pkg.covered")\n', id="another-module"),
        pytest.param('importlib.reload("pkg.covered")\n', id="reload"),
        pytest.param("TEXT = 'importlib.import_module(\"pkg.covered\")'\n", id="call-text-in-a-string"),
    ],
)
def test_any_other_spelling_of_a_dynamic_import_does_not_reach_the_module(tmp_path: Path, call: str) -> None:
    reached = _reached_through_package(tmp_path, "", f"import importlib\n\n{call}")
    assert "pkg.covered" not in reached.directly | reached.indirectly


def test_a_module_reached_both_ways_is_reported_as_reached_directly(tmp_path: Path) -> None:
    test = f'import importlib\n\nimport pkg.covered\n{_IMPORT_FROM_PACKAGE}\nimportlib.import_module("pkg.covered")\n'
    assert _reached_through_package(tmp_path, _RE_EXPORT, test) == ReachedModules(
        directly=frozenset({"importlib", "pkg", "pkg.covered"}), indirectly=frozenset()
    )


def test_a_relative_import_in_a_test_package_follows_the_re_export(tmp_path: Path) -> None:
    relative_test = "project/src/pkg/tests/test_relative.py"
    files = {**_SOURCES, _PACKAGE_INIT: _RE_EXPORT, relative_test: "from .. import thing\n"}
    assert _reached(tmp_path, files, relative_test) == ReachedModules(
        directly=frozenset({"pkg"}), indirectly=frozenset({"pkg.covered"})
    )


def test_a_tracked_symlink_to_a_package_init_outside_the_worktree_is_not_read(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    files = {**_SOURCES, _TEST: _IMPORT_FROM_PACKAGE}
    _write_files(tmp_path, {"outside/__init__.py": _RE_EXPORT})
    _write_files(worktree, files)
    (worktree / _PACKAGE_INIT).symlink_to(tmp_path / "outside" / "__init__.py")
    reached_by_test_file = modules_reached_by_test_file([_TEST], [*files, _PACKAGE_INIT], str(worktree))
    assert reached_by_test_file == {_TEST: _ONLY_THE_PACKAGE}


def test_a_broken_or_symlinked_test_file_is_absent_from_the_result(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    broken_test = "project/tests/test_broken.py"
    linked_test = "project/tests/test_linked.py"
    missing_test = "project/tests/test_missing.py"
    files = {**_SOURCES, _TEST: "import pkg.covered\n", broken_test: "import pkg.covered\ndef (:\n"}
    _write_files(tmp_path, {"outside/test_elsewhere.py": "import pkg.covered\n"})
    _write_files(worktree, files)
    (worktree / linked_test).symlink_to(tmp_path / "outside" / "test_elsewhere.py")
    test_files = [_TEST, broken_test, linked_test, missing_test]
    reached_by_test_file = modules_reached_by_test_file(test_files, [*files, linked_test], str(worktree))
    assert list(reached_by_test_file) == [_TEST]
