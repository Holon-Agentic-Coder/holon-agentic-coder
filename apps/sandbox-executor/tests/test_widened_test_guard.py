from __future__ import annotations

import argparse
import ast
import json
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import resolver_test_failure, review_loop, saved_fix_check
from sandbox_executor.entrypoint.contradicting_test_proof import weakenings
from sandbox_executor.entrypoint.review_loop_commit import CommitCallbacks, CommitOptions, _commit_resolution
from sandbox_executor.entrypoint.review_loop_prompt import _build_resolver_prompt, weakened_test_refusal
from sandbox_executor.entrypoint.test_run_entries import RESOLVER_PRE_PUSH_RUNS
from sandbox_executor.entrypoint.weakened_test_rules import (
    CASE_RULE,
    CHECK_RULE,
    COLLECTION_RULE,
    CONSTANT_RULE,
    STOP_RULE,
    STRUCTURE_RULE,
)
from sandbox_executor.out_of_touch_set_evidence import CONTRADICTING_TEST_REASON, widened_test_files
from sandbox_executor.review_report import FindingDisposition

from tests.git_global_isolation import isolate_git_global_config
from tests.process_helpers import checked_git
from tests.test_resolver_real_failures import make_repo

BRANCH = "I-100-intent/P-200-plan/E-300-run/_"
STORE = "src/store.py"
GUARDED = "tests/test_rows.py"
OTHER_TEST = "tests/test_other.py"
TOUCH_SET = (STORE, GUARDED, OTHER_TEST)
OTHER_ON_MAIN = "def test_other():\n    assert True\n"
ROWS = """\
import warnings

import pytest

from src.store import title_of

FIRST = "first"
KNOWN = [FIRST, "second"]
LENGTHS = ["short", "long"]
SPELLINGS = ["lower", "upper"]
OLD = False


def _check_title(row, expected):
    assert title_of(row) == expected


def _check_all(rows):
    for each in rows:
        _check_title(each, each["name"])


@pytest.fixture
def row():
    return {"name": FIRST}


@pytest.fixture(params=["name", "alias"])
def key(request):
    return request.param


@pytest.fixture(params=LENGTHS)
def length(request):
    return request.param


@pytest.fixture(params=[*SPELLINGS])
def spelling(request):
    return request.param


def test_first(row):
    assert title_of(row) == FIRST


@pytest.mark.usefixtures("row")
@pytest.mark.parametrize("title", ["a", "b"], ids=["one", "two"])
def test_titles(title):
    for known in KNOWN:
        assert known
    _check_title({"name": title}, title)


def test_all(row):
    if OLD:
        pytest.skip("old rows")
    if row is None:
        return
    for name in ("a", "b"):
        if not name:
            continue
        assert title_of({"name": name})
    OLD and pytest.xfail("old")
    _check_all([row])


class TestMissing:
    def test_raises(self):
        with pytest.raises(KeyError, match="name"):
            title_of({})

    def test_warns(self):
        with pytest.warns(UserWarning):
            warnings.warn("old", UserWarning, stacklevel=1)

    def test_mock(self, mocker):
        reader = mocker.Mock()
        reader(1)
        reader.assert_called_once_with(1)
"""
SCOPES = """\
import contextlib
import math
import re
from pathlib import Path

import pytest

from src import config
from src.store import Money, Store, is_title, matches, title_of

LOADED = ["short", "long"]
GIVEN = {"name": "a"}
SHARED = "shared"
BUILT_FROM = "built"
PATTERN = "a+"
BEHIND = "a"
COUNTED = ["a", "b"]
KEY = "key"
SHAPED = {"name": "a"}
HOME = "home"
HANDED = "a"
LISTED = {"title": "a"}
RESULT = title_of({"name": "home"})
TABLE = [({"name": "a"}, "a"), ({"name": "b"}, "b")]


class _FakeLog:
    def __init__(self):
        self.lines = []

    def has(self, line):
        return line in self.lines


@pytest.fixture
def stored(tmp_path):
    store = Store(tmp_path)
    yield store


@pytest.fixture
def titled():
    return title_of({"name": "a"})


def _check_found(found, wanted="a"):
    assert found == wanted


def _check_handed_on(found, *, title):
    _check_found(found, title)


def _letters():
    return ["a", "b"]


def _pairs():
    return _letters()


def _sizes():
    return [1, 2]


def _rows():
    return [{"name": "a"}, {"name": "b"}]


def _each_row():
    for name in ("a", "b"):
        yield {"name": name}


BUILT = _sizes()


@pytest.fixture(params=_letters())
def letter(request):
    return request.param


@pytest.mark.parametrize("pair", _pairs())
def test_pairs(pair):
    assert title_of({"name": pair}) == pair


@pytest.mark.parametrize("size", BUILT)
def test_sizes(size):
    assert title_of({"name": size}) == size


def test_local_rows():
    store = Store()
    rows = [{"name": "a"}, {"name": "b"}]
    for row in rows:
        assert title_of(row)
    others = list(LOADED)
    assert all(title_of({"name": other}) for other in others)


def test_filled_rows():
    filled = []
    for name in ["a", "b", "c"]:
        filled.append({"name": name})
    for row in filled:
        assert title_of(row)


def test_supplied_rows():
    for row in _rows():
        assert title_of(row)
    for row in _each_row():
        assert title_of(row)


def test_expected():
    row = {"name": "a"}
    expected = "a"
    found = title_of(row)
    assert found == expected
    _check_found(title_of(row), expected)
    listed = {"title": "a"}
    listed["size"] = 1
    listed.setdefault("kind", "row")
    assert found == listed
    assert found == LISTED
    _check_found(title_of(row), "a")
    _check_found(title_of(row), HANDED)
    _check_found(title_of(row))
    _check_handed_on(title_of(row), title="b")


def test_flag():
    old = False
    if old:
        pytest.skip("old rows")
    with contextlib.suppress(KeyError):
        assert title_of({"name": "a"})


def test_given():
    store = Store()
    assert title_of(GIVEN) == "a"
    assert store.title_of(GIVEN) == "a"
    assert title_of(GIVEN)


@pytest.mark.parametrize("key, wanted", [("name", "a")])
def test_given_with_a_case(key, wanted):
    assert wanted == title_of(GIVEN, key)


def test_wanted_forms(row):
    found = title_of(row)
    assert title_of(SHARED) == SHARED
    assert found == Store(BUILT_FROM)
    assert re.search(PATTERN, found) is not None
    assert len(COUNTED) == title_of(row)
    behind = BEHIND
    assert found == behind


def test_builtin_names(stored):
    store = Store()
    assert store.get(KEY) == "a"
    assert store.has(SHAPED)
    assert not stored.has("title", KEY)
    assert stored.get(KEY) == "b"


def test_table():
    for given, wanted in TABLE:
        assert title_of(given, KEY) == wanted
    assert title_of(KEY) == pytest.approx(1.5)


def test_expected_paths(row, titled, conftest_store):
    calls = []
    title_of(row, on_call=calls.append)
    if row:
        found = title_of(row)
        for part in found:
            title = part
    log = _FakeLog()
    title_of(row, log=log)
    assert LINE


def test_missing():
    with pytest.raises(KeyError):
        title_of({})
    with pytest.raises(KeyError):
        list(Store({}).titles({}))


class RowCases:
    KEPT = ["kept"]


class TestScopes(RowCases):
    CASES = ["a", "b"]
    WANTED = "wanted"
    LIMIT = 3
    GIVEN = {"name": "wanted"}
    NAMES = ["c", "d"]
    TITLES = ["e", "f"]
    UNREAD = {"name": "a"}

    def setup_method(self):
        self.store = Store()
        self.found = title_of({"name": "home"})
        self.rows = [{"name": "a"}]
        self.row = {"name": "wanted"}

    @staticmethod
    def _more():
        return ["g"]

    @pytest.mark.parametrize("case", CASES)
    def test_cases(self, case):
        assert title_of({"name": case}) == case

    def test_wanted(self):
        assert title_of(self.row) == self.WANTED
        assert title_of(self.GIVEN) == self.WANTED

    @classmethod
    def test_limit(cls):
        assert len(title_of({"name": "abc"})) == cls.LIMIT

    def test_store(self):
        assert self.store.has(KEY)

    def test_kept(self):
        assert SELF_LINE

    def test_names(self):
        for name in self.NAMES:
            assert title_of({"name": name})
        for title in TestScopes.TITLES:
            assert title_of({"name": title})
        for kept in self.KEPT:
            assert title_of({"name": kept})
        for row in self.rows:
            assert title_of(row)
        for more in self._more():
            assert title_of({"name": more})
"""

EXPECTED_IN_A_CALL = [
    "RESULT == Path(HOME)",
    "Path(HOME) == RESULT",
    "config.ROOT == Path(HOME)",
    "title == Money(HOME)",
    "calls == [Path(HOME)]",
    "titled == Path(HOME)",
    "titled.get(HOME) == 1",
    "conftest_store.has(HOME)",
    "log.has(HOME)",
    "matches(title, HOME)",
    "matches(title_of(row), HOME)",
    "math.isclose(title, HOME)",
    "Path(HOME).is_file()",
    "title_of(row) == pytest.approx(HOME)",
]
EXPECTED_ON_SELF = [
    "self.found == Path(HOME)",
    "math.isclose(self.found, HOME)",
    "self.found.matches(HOME)",
    "self.unknown == Path(HOME)",
]

Repair = tuple[str, str]

_FIRST_CHECK = "    assert title_of(row) == FIRST\n"
_PARAMETRIZE = '@pytest.mark.parametrize("title", ["a", "b"], ids=["one", "two"])\n'

REFUSED: dict[str, tuple[Repair, str]] = {
    "assert-removed": ((_FIRST_CHECK, "    title_of(row)\n"), CHECK_RULE),
    "assert-changed": ((_FIRST_CHECK, "    assert title_of(row)\n"), CHECK_RULE),
    "assert-under-a-condition": ((_FIRST_CHECK, f"    if row:\n    {_FIRST_CHECK}"), CHECK_RULE),
    "assert-error-swallowed": (
        (_FIRST_CHECK, f"    try:\n    {_FIRST_CHECK}    except AssertionError:\n        pass\n"),
        CHECK_RULE,
    ),
    "assert-error-suppressed": (
        (_FIRST_CHECK, f"    with contextlib.suppress(AssertionError):\n    {_FIRST_CHECK}"),
        CHECK_RULE,
    ),
    "assert-in-a-helper-changed": (("== expected", "is not None"), CHECK_RULE),
    "checking-helper-no-longer-called": (('    _check_title({"name": title}, title)\n', ""), CHECK_RULE),
    "raises-changed": (("pytest.raises(KeyError,", "pytest.raises(Exception,"), CHECK_RULE),
    "raises-match-removed": ((', match="name")', ")"), CHECK_RULE),
    "warns-changed": (("pytest.warns(UserWarning)", "pytest.warns(Warning)"), CHECK_RULE),
    "warns-removed": (("with pytest.warns(UserWarning)", "with warnings.catch_warnings()"), CHECK_RULE),
    "assert-method-changed": (("assert_called_once_with(1)", "assert_called()"), CHECK_RULE),
    "loop-around-a-check-emptied": (("in KNOWN:", "in []:"), CHECK_RULE),
    "constant-read-by-a-check": (('FIRST = "first"', 'FIRST = "title"'), CONSTANT_RULE),
    "constant-of-a-loop": (('KNOWN = [FIRST, "second"]', "KNOWN = []"), CONSTANT_RULE),
    "constant-cleared-later": (('"second"]\n', '"second"]\nKNOWN.clear()\n'), CONSTANT_RULE),
    "test-renamed": (("def test_first(", "def test_the_first("), STRUCTURE_RULE),
    "test-no-longer-collected": (("def test_first(", "def first("), STRUCTURE_RULE),
    "test-under-a-condition": (
        (f"def test_first(row):\n{_FIRST_CHECK}", f"if FIRST:\n    def test_first(row):\n    {_FIRST_CHECK}"),
        STRUCTURE_RULE,
    ),
    "test-defined-again": (
        (f"{_FIRST_CHECK}", f"{_FIRST_CHECK}\n\ndef test_first(row):\n    pass\n"),
        STRUCTURE_RULE,
    ),
    "test-rebound": ((_FIRST_CHECK, f"{_FIRST_CHECK}\n\ntest_first = None\n"), STRUCTURE_RULE),
    "helper-defined-again": (
        ("def test_first(", "def _check_title(row, expected):\n    pass\n\n\ndef test_first("),
        STRUCTURE_RULE,
    ),
    "helper-rebound": (("def test_first(", "_check_title = print\n\n\ndef test_first("), STRUCTURE_RULE),
    "helper-rebound-in-a-test": (("    for known in", "    _check_title = print\n    for known in"), STRUCTURE_RULE),
    "helper-rebound-by-an-import": (
        ("def test_first(", "from src.store import title_of as _check_title\n\n\ndef test_first("),
        STRUCTURE_RULE,
    ),
    "helper-patched": (
        ("    _check_all([row])", '    mock.patch("tests.test_rows._check_title").start()\n    _check_all([row])'),
        STRUCTURE_RULE,
    ),
    "wrapper-rebound": (("def test_first(", "_check_all = print\n\n\ndef test_first("), STRUCTURE_RULE),
    "helper-decorated": (("def _check_title(", "@mock.create_autospec\ndef _check_title("), CASE_RULE),
    "wrapper-no-longer-called": (("    _check_all([row])\n", ""), CHECK_RULE),
    "early-return-in-a-wrapper": (("(rows):\n", "(rows):\n    return\n"), STOP_RULE),
    "class-renamed": (("class TestMissing:", "class TestAbsent:"), STRUCTURE_RULE),
    "class-with-a-constructor": (
        ("class TestMissing:\n", "class TestMissing:\n    def __init__(self):\n        pass\n\n"),
        COLLECTION_RULE,
    ),
    "case-removed": (('["a", "b"], ids=["one", "two"]', '["a"], ids=["one"]'), CASE_RULE),
    "case-renamed": (('ids=["one", "two"]', 'ids=["one", "other"]'), CASE_RULE),
    "parametrize-removed": ((_PARAMETRIZE, ""), CASE_RULE),
    "fixture-case-removed": (('params=["name", "alias"]', 'params=["name"]'), CASE_RULE),
    "fixture-case-of-a-constant-removed": (('["short", "long"]', '["short"]'), CONSTANT_RULE),
    "fixture-case-of-an-unpacked-constant-removed": (('["lower", "upper"]', '["lower"]'), CONSTANT_RULE),
    "decorator-added": (("def test_first(", "@pytest.mark.slow\ndef test_first("), CASE_RULE),
    "skip-mark": (("def test_first(", "@pytest.mark.skip\ndef test_first("), STOP_RULE),
    "skipif-mark": (("def test_first(", "@pytest.mark.skipif(True, reason='x')\ndef test_first("), STOP_RULE),
    "xfail-mark": (("def test_first(", "@pytest.mark.xfail\ndef test_first("), STOP_RULE),
    "skip-in-a-fixture": (('    return {"name": FIRST}', "    pytest.skip('old')"), STOP_RULE),
    "xfail-mark-by-its-name": ((_FIRST_CHECK, f'    request.node.add_marker("xfail")\n{_FIRST_CHECK}'), STOP_RULE),
    "xfail-mark-applied-by-its-name": ((_FIRST_CHECK, f'    request.applymarker("xfail")\n{_FIRST_CHECK}'), STOP_RULE),
    "xfail-mark-object-added": (
        (_FIRST_CHECK, f"    request.node.add_marker(pytest.mark.xfail)\n{_FIRST_CHECK}"),
        STOP_RULE,
    ),
    "call-in-a-raises-block-replaced": (("title_of({})", 'raise KeyError("name")'), CHECK_RULE),
    "raise-before-the-call-in-a-raises-block": (
        ("            title_of({})", '            raise KeyError("name")\n            title_of({})'),
        STOP_RULE,
    ),
    "call-in-a-warns-block-replaced": (('warnings.warn("old", UserWarning, stacklevel=1)', "_old()"), CHECK_RULE),
    "importorskip": (("FIRST = ", 'pytest.importorskip("absent")\nFIRST = '), STOP_RULE),
    "imported-skip": (("import pytest\n", "import pytest\nfrom pytest import skip as wait\n"), STOP_RULE),
    "skip-test-error": ((_FIRST_CHECK, f"    raise SkipTest\n{_FIRST_CHECK}"), STOP_RULE),
    "early-return": ((_FIRST_CHECK, f"    return\n{_FIRST_CHECK}"), STOP_RULE),
    "early-return-in-a-helper": (("expected):\n", "expected):\n    return\n"), STOP_RULE),
    "continue-before-a-check": (("in KNOWN:\n", "in KNOWN:\n        continue\n"), STOP_RULE),
    "conditional-skip-always": (("    if OLD:\n", "    if True:\n"), STOP_RULE),
    "conditional-skip-moved-out": (
        ('    if OLD:\n        pytest.skip("', '    if OLD:\n        pass\n    pytest.skip("'),
        STOP_RULE,
    ),
    "conditional-return-always": (("    if row is None:\n", "    if row is not None:\n"), STOP_RULE),
    "conditional-continue-always": (("        if not name:\n", "        if name:\n"), STOP_RULE),
    "short-circuit-always": (("    OLD and pytest", "    True and pytest"), STOP_RULE),
    "constant-of-a-stop-condition": (("OLD = False", "OLD = True"), CONSTANT_RULE),
    "module-mark": (("FIRST = ", "pytestmark = pytest.mark.slow\nFIRST = "), COLLECTION_RULE),
    "class-not-collected": (("class TestMissing:\n", "class TestMissing:\n    __test__ = False\n\n"), COLLECTION_RULE),
    "test-not-collected": ((_FIRST_CHECK, f"{_FIRST_CHECK}\n\ntest_first.__test__ = False\n"), COLLECTION_RULE),
    "collection-hook": (
        ("FIRST = ", "def pytest_generate_tests(metafunc):\n    pass\n\n\nFIRST = "),
        COLLECTION_RULE,
    ),
}
# why: these are the refused forms the acceptance criterion names, so they are proven on the whole commit path.
REFUSED_ON_THE_COMMIT_PATH = [
    *("assert-removed", "assert-changed", "raises-changed", "raises-match-removed", "warns-removed", "test-renamed"),
    *("class-renamed", "case-removed", "case-renamed", "skip-mark", "skipif-mark", "xfail-mark", "importorskip"),
    *("early-return", "conditional-skip-always", "helper-defined-again"),
]
ACCEPTED: dict[str, Repair] = {
    "unchanged": ("", ""),
    "fixture-data": ('return {"name": FIRST}', 'return {"title": FIRST}'),
    "set-up-of-a-raises-block": ("title_of({})", 'title_of({"name": None})'),
    "argument-of-a-checking-helper": ('_check_title({"name": title}', '_check_title({"title": title}'),
    "fixture-param-data": ('params=["name", "alias"]', 'params=["title", "alias"]'),
    "set-up-line-before-a-check": (_FIRST_CHECK, f'    row["title"] = row.pop("name")\n{_FIRST_CHECK}'),
    "usefixtures-mark": ("def test_first(", '@pytest.mark.usefixtures("key")\ndef test_first('),
    "import-moved": ("from src.store import title_of", "from src.titles import title_of"),
    "new-fixture": ("def test_first(", "@pytest.fixture\ndef title():\n    return 1\n\n\ndef test_first("),
    "new-test": ("def test_first(", "def test_zero():\n    assert FIRST\n\n\ndef test_first("),
    "check-added": (_FIRST_CHECK, f"{_FIRST_CHECK}    assert row\n"),
    "argument-of-a-wrapper": ("_check_all([row])", "_check_all([row, row])"),
    "conditional-skip-removed": ('    if OLD:\n        pytest.skip("old rows")\n', ""),
    "new-class-with-a-method-named-like-a-helper": (
        "def test_first(",
        "class FakeRows:\n    def _check_all(self):\n        self.all = []\n\n\ndef test_first(",
    ),
    "formatting-of-a-check": (_FIRST_CHECK, "    assert (title_of(row)\n            == FIRST)  # same check\n"),
}
_LISTED_CHECK = "    assert found == listed\n"
_CHANGES_IN_PLACE = [
    *("listed['a'] = 9", "listed['a']['b'] = 9", "del listed['size']", "listed.update(a=9)", "listed.sort()"),
    *("old = listed.setdefault('a', 9)", "LISTED['a'] = 9", "LISTED.update(a=9)", "LISTED.clear()"),
]
_LOCAL_ROWS = 'rows = [{"name": "a"}, {"name": "b"}]'
REFUSED_IN_A_SCOPE: dict[str, tuple[Repair, str]] = {
    "suppressed-error-changed": (("suppress(KeyError)", "suppress(AssertionError)"), CHECK_RULE),
    "suppressed-error-added": (("suppress(KeyError)", "suppress(KeyError, AssertionError)"), CHECK_RULE),
    "class-cases-of-a-parametrize": (('CASES = ["a", "b"]', 'CASES = ["a"]'), CONSTANT_RULE),
    "class-value-read-through-self": (('WANTED = "wanted"', 'WANTED = "title"'), CONSTANT_RULE),
    "class-value-read-through-cls": (("LIMIT = 3", "LIMIT = 4"), CONSTANT_RULE),
    "class-value-read-through-its-class": (('TITLES = ["e", "f"]', "TITLES = []"), CONSTANT_RULE),
    "class-list-of-a-loop": (('NAMES = ["c", "d"]', "NAMES = []"), CONSTANT_RULE),
    "class-list-of-a-base-class": (('KEPT = ["kept"]', "KEPT = []"), CONSTANT_RULE),
    "class-list-replaced-in-set-up": (
        ("        self.row = ", "        self.NAMES = []\n        self.row = "),
        CONSTANT_RULE,
    ),
    "class-value-replaced-in-set-up": (
        ("        self.row = ", '        self.WANTED = "title"\n        self.row = '),
        CONSTANT_RULE,
    ),
    "class-list-replaced-from-the-module": (
        ("class TestScopes(RowCases):", "RowCases.KEPT = []\n\n\nclass TestScopes(RowCases):"),
        CONSTANT_RULE,
    ),
    "instance-list-of-a-loop": (('self.rows = [{"name": "a"}]', "self.rows = []"), CONSTANT_RULE),
    "method-that-supplies-a-loop": (('return ["g"]', "return []"), CONSTANT_RULE),
    "function-that-supplies-cases": (('    return ["a", "b"]', '    return ["a"]'), CONSTANT_RULE),
    "function-between-the-cases-and-the-test": (("    return _letters()", "    return _letters()[:1]"), CONSTANT_RULE),
    "function-that-supplies-a-constant-list": (("    return [1, 2]", "    return [1]"), CONSTANT_RULE),
    "function-that-supplies-a-loop": (('    return [{"name": "a"}, {"name": "b"}]', "    return []"), CONSTANT_RULE),
    "generator-that-supplies-a-loop": (
        ('    for name in ("a", "b"):\n        yield', "    for name in ():\n        yield"),
        CONSTANT_RULE,
    ),
    "local-list-emptied": ((_LOCAL_ROWS, "rows = []"), CONSTANT_RULE),
    "local-list-cleared": ((_LOCAL_ROWS, f"{_LOCAL_ROWS}\n    rows.clear()"), CONSTANT_RULE),
    "local-list-sliced-away": ((_LOCAL_ROWS, f"{_LOCAL_ROWS}\n    rows[:] = []"), CONSTANT_RULE),
    "local-list-replaced": ((_LOCAL_ROWS, f"{_LOCAL_ROWS}\n    rows = []"), CONSTANT_RULE),
    "local-list-of-a-comprehension-emptied": (("others = list(LOADED)", "others = []"), CONSTANT_RULE),
    "loop-that-fills-a-local-list": (('["a", "b", "c"]', "[]"), CONSTANT_RULE),
    "constant-behind-a-local-list": (('LOADED = ["short", "long"]', "LOADED = []"), CONSTANT_RULE),
    "constant-hidden-by-a-local-list": (("    others = ", "    LOADED = []\n    others = "), CONSTANT_RULE),
    "local-expected-value": (('expected = "a"', 'expected = "b"'), CONSTANT_RULE),
    "local-result-no-longer-computed": (("found = title_of(row)", 'found = "a"'), CONSTANT_RULE),
    "constant-given-and-expected": (('SHARED = "shared"', 'SHARED = "title"'), CONSTANT_RULE),
    "constant-of-a-built-expected-value": (('BUILT_FROM = "built"', 'BUILT_FROM = "title"'), CONSTANT_RULE),
    "constant-behind-an-expected-value": (('BEHIND = "a"', 'BEHIND = "b"'), CONSTANT_RULE),
    "constant-pattern": (('PATTERN = "a+"', 'PATTERN = ""'), CONSTANT_RULE),
    "constant-counted-by-a-builtin": (('COUNTED = ["a", "b"]', 'COUNTED = ["a"]'), CONSTANT_RULE),
    "call-in-a-raises-block-replaced": (("        title_of({})\n", '        {}["name"]\n'), CHECK_RULE),
    "wrapped-call-in-a-raises-block-replaced": (("list(Store({}).titles({}))", 'list({}["name"])'), CHECK_RULE),
    **{line: ((_LISTED_CHECK, f"    {line}\n{_LISTED_CHECK}"), CONSTANT_RULE) for line in _CHANGES_IN_PLACE},
    "item-of-an-expected-value-changed": (('listed["size"] = 1', 'listed["size"] = 2'), CONSTANT_RULE),
    "default-item-of-an-expected-value-changed": (('("kind", "row")', '("kind", "title")'), CONSTANT_RULE),
    "class-value-changed-in-a-test": (
        ("== self.WANTED\n", "== self.WANTED\n        self.WANTED.pop()\n"),
        CONSTANT_RULE,
    ),
    "literal-given-to-a-helper": (('_check_found(title_of(row), "a")', '_check_found(title_of(row), "b")'), CHECK_RULE),
    "constant-given-to-a-helper": (('HANDED = "a"', 'HANDED = "b"'), CONSTANT_RULE),
    "default-of-a-helper-replaced": (("_check_found(title_of(row))", '_check_found(title_of(row), "b")'), CHECK_RULE),
    "default-of-a-helper-changed": (('wanted="a"', 'wanted="b"'), CONSTANT_RULE),
    "literal-that-a-helper-hands-on": (('title="b")', 'title="a")'), CHECK_RULE),
    "local-flag-of-a-skip": (("old = False", "old = True"), CONSTANT_RULE),
}
ACCEPTED_IN_A_SCOPE: dict[str, Repair] = {
    "constant-given-to-methods-named-like-builtins": ('KEY = "key"', 'KEY = "title"'),
    "constant-given-to-a-bare-method-of-a-local-object": ('SHAPED = {"name": "a"}', 'SHAPED = {"title": "a"}'),
    "local-row-data": (_LOCAL_ROWS, 'rows = [{"title": "a"}, {"title": "b"}]'),
    "filled-row-data": ('filled.append({"name": name})', 'filled.append({"title": name})'),
    "supplied-row-data": ('return [{"name": "a"}, {"name": "b"}]', 'return [{"title": "a"}, {"title": "b"}]'),
    "yielded-row-data": ('yield {"name": name}', 'yield {"title": name}'),
    "row-given-to-a-helper": ("_check_found(title_of(row), HANDED)", '_check_found(title_of({"title": "a"}), HANDED)'),
    "row-changed-for-a-helper": ("    found = title_of(row)\n", '    row["title"] = 1\n    found = title_of(row)\n'),
    "local-set-up-object": ("store = Store()", 'store = Store("title")'),
    "row-behind-an-expected-value": ('    row = {"name": "a"}', '    row = {"title": "a"}'),
    "argument-of-the-measured-call": ("found = title_of(row)", 'found = title_of({"title": "a"})'),
    "instance-row-data": ('self.row = {"name": "wanted"}', 'self.row = {"title": "wanted"}'),
    "instance-list-data": ('self.rows = [{"name": "a"}]', 'self.rows = [{"title": "a"}]'),
    "constant-given-to-the-measured-call": ('GIVEN = {"name": "a"}', 'GIVEN = {"title": "a"}'),
    "class-value-given-to-the-measured-call": ('GIVEN = {"name": "wanted"}', 'GIVEN = {"title": "wanted"}'),
    "arguments-in-a-raises-block": ("list(Store({}).titles({}))", "list(Store().titles(dict(title=None)))"),
    "class-data-no-check-reads": ('UNREAD = {"name": "a"}', 'UNREAD = {"title": "a"}'),
    "class-data-added": ("    LIMIT = 3\n", '    LIMIT = 3\n    EXTRA = {"title": "a"}\n'),
    "set-up-line-in-a-method": ("        self.row = ", "        self.store = Store()\n        self.row = "),
}


def _repaired(repair: Repair, on_main: str = ROWS) -> str:
    old, new = repair
    assert old in on_main
    return on_main.replace(old, new, 1) if old else on_main


@pytest.mark.parametrize(("repair", "rule"), REFUSED.values(), ids=REFUSED)
def test_a_weaker_form_breaks_its_rule(repair: Repair, rule: str) -> None:
    found = weakenings(ast.parse(ROWS), ast.parse(_repaired(repair)))

    assert rule in {weakening.rule for weakening in found}


@pytest.mark.parametrize("repair", ACCEPTED.values(), ids=ACCEPTED)
def test_a_set_up_repair_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(ROWS), ast.parse(_repaired(repair))) == []


@pytest.mark.parametrize(("repair", "rule"), REFUSED_IN_A_SCOPE.values(), ids=REFUSED_IN_A_SCOPE)
def test_a_weaker_value_in_any_scope_breaks_its_rule(repair: Repair, rule: str) -> None:
    found = weakenings(ast.parse(SCOPES), ast.parse(_repaired(repair, SCOPES)))

    assert {weakening.rule for weakening in found} == {rule}


@pytest.mark.parametrize("repair", ACCEPTED_IN_A_SCOPE.values(), ids=ACCEPTED_IN_A_SCOPE)
def test_a_set_up_repair_in_any_scope_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(SCOPES), ast.parse(_repaired(repair, SCOPES))) == []


@pytest.mark.parametrize("check", [*EXPECTED_IN_A_CALL, *EXPECTED_ON_SELF])
def test_a_changed_constant_in_a_call_next_to_a_result_is_refused(check: str) -> None:
    line = "SELF_LINE" if check in EXPECTED_ON_SELF else "LINE"
    on_main = SCOPES.replace(f"assert {line}\n", f"assert {check}\n")
    repaired = _repaired(('HOME = "home"', 'HOME = "title"'), on_main)

    assert check in on_main
    assert {found.rule for found in weakenings(ast.parse(on_main), ast.parse(repaired))} == {CONSTANT_RULE}


def _plan_row(*widened: str, reason: str = CONTRADICTING_TEST_REASON) -> dict[str, Any]:
    entries = [{"path": path, "reason": f"finding R1-F1: {reason}", "stage": "review"} for path in widened]
    return {"plan_id": "P-200-plan", "intent_branch": "I-100-intent", "ledger_revision": 1, "scope_widening": entries}


def _repo(tmp_path: Path, rows: list[dict[str, Any]] | None = None, main_rows: str = ROWS) -> Path:
    on_main = {
        ".gitignore": ".holon/\n__pycache__/\n",
        STORE: 'def title_of(row):\n    return row["name"]\n',
        GUARDED: main_rows,
        OTHER_TEST: OTHER_ON_MAIN,
    }
    ledger = "".join(f"{json.dumps(row)}\n" for row in (rows or [_plan_row(GUARDED), _plan_row()]))
    on_branch = {
        STORE: 'def title_of(row):\n    return row["title"]\n',
        "holon-knowledge/ledger/plans.jsonl": ledger,
    }
    repo = make_repo(tmp_path, on_main, on_branch)
    checked_git(repo, "checkout", "-q", "-b", BRANCH)
    return repo


def _commit(repo: Path) -> tuple[bool, str | None]:
    applied = FindingDisposition("R1-F1", "nit", STORE, 1, "wrong key", disposition="applied")
    head = checked_git(repo, "rev-parse", "HEAD")
    callbacks = CommitCallbacks(
        run_cmd=partial(subprocess.run, text=True, capture_output=True),
        verify_before_push=lambda _repo, _iteration: (True, True, None),
        checked=lambda cmd, cwd, _stage: subprocess.run(cmd, cwd=cwd, check=True, text=True, capture_output=True),
        restore_budget_config=lambda _repo, _intent: None,
        log_stderr=lambda _message: None,
    )
    options = CommitOptions(pre_resolver_head=head, touch_set=TOUCH_SET)
    _, new_head, lint_ok, tests_ok, error = _commit_resolution(
        str(repo), BRANCH, 1, (applied,), options, callbacks=callbacks
    )
    committed = checked_git(repo, "rev-parse", "HEAD") != head
    assert lint_ok is tests_ok is committed is (new_head != head)
    assert committed or checked_git(repo, "diff", "--cached", "--name-only") == ""
    return committed, error


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (repo / name).write_text(content, encoding="utf-8")


@pytest.mark.parametrize("form", REFUSED_ON_THE_COMMIT_PATH)
def test_a_weakened_test_is_never_committed(form: str, tmp_path: Path) -> None:
    repair, rule = REFUSED[form]
    repo = _repo(tmp_path)
    _write(repo, {GUARDED: _repaired(repair)})

    committed, error = _commit(repo)

    assert not committed and error is not None
    assert error.startswith("weakened_test_violation: ")
    assert GUARDED in error and rule in error


@pytest.mark.parametrize("form", ["fixture-data", "set-up-line-before-a-check"])
def test_a_set_up_repair_is_committed(form: str, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write(repo, {GUARDED: _repaired(ACCEPTED[form])})

    assert _commit(repo) == (True, None)
    assert checked_git(repo, "show", f"HEAD:{GUARDED}") == _repaired(ACCEPTED[form]).strip()


def _link(guarded: Path) -> None:
    guarded.rename(guarded.parent.parent.parent / "outside.py")
    guarded.symlink_to(guarded.parent.parent.parent / "outside.py")


@pytest.mark.parametrize(
    ("damage", "named"),
    [
        (Path.unlink, "deleted or renamed"),
        (lambda guarded: guarded.rename(guarded.with_name("test_other.py")), "deleted or renamed"),
        (_link, "no longer a regular file"),
        (lambda guarded: guarded.write_bytes(b"def test_first(:\n"), "cannot be parsed"),
        (lambda guarded: guarded.write_bytes(b"\xff\xfe\x00"), "cannot be read"),
    ],
    ids=["deleted", "renamed", "linked", "garbled", "scrambled"],
)
def test_a_file_that_cannot_be_compared_is_refused(
    damage: Callable[[Path], object], named: str, tmp_path: Path
) -> None:
    repo = _repo(tmp_path)
    damage(repo / GUARDED)

    committed, error = _commit(repo)

    assert not committed and error is not None and named in error


def test_an_edit_of_the_plan_rows_in_the_worktree_does_not_hide_the_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write(repo, {"holon-knowledge/ledger/plans.jsonl": "", GUARDED: _repaired(REFUSED["assert-removed"][0])})

    assert widened_test_files(str(repo), BRANCH) == (GUARDED,)
    refusal = weakened_test_refusal(str(repo), BRANCH, "HEAD")
    assert refusal is not None and CHECK_RULE in refusal


def test_a_file_that_was_widened_for_another_reason_is_not_compared(tmp_path: Path) -> None:
    asked_for = _plan_row(OTHER_TEST, reason="requires out-of-touch-set edit")
    other_plan = {**_plan_row(OTHER_TEST), "plan_id": "P-201-plan"}
    repo = _repo(tmp_path, [_plan_row(GUARDED), asked_for, other_plan])
    _write(repo, {OTHER_TEST: "def test_other():\n    pass\n"})

    assert _commit(repo) == (True, None)


def test_a_missing_merge_base_refuses_the_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setenv("HOLON_TARGET_BRANCH", "no-such-branch")
    _write(repo, {GUARDED: _repaired(ACCEPTED["fixture-data"])})

    committed, error = _commit(repo)

    assert not committed and error is not None and "no merge base" in error


def test_the_prompt_names_the_file_and_the_limits_only_when_a_file_is_guarded(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    guarded = _build_resolver_prompt(str(repo), BRANCH, 1, [], ".holon/out.json", touch_set=TOUCH_SET)
    elsewhere = _build_resolver_prompt(
        str(repo), "I-100-intent/P-201-plan/_", 1, [], ".holon/out.json", touch_set=TOUCH_SET
    )

    assert "## Tests From Main You May Repair" in guarded and f"- `{GUARDED}`" in guarded
    assert CONTRADICTING_TEST_REASON in guarded
    assert all(form in guarded for form in ("assert store.has(GIVEN)", "client.get(GIVEN)", "matches(found, WANTED)"))
    assert all(form in guarded for form in ("removed call under test", "`setattr`", "stub, patch or local function"))
    assert "Tests From Main" not in elsewhere


class _ContainerRun:
    def __init__(self, repo: Path, monkeypatch: pytest.MonkeyPatch, failing_runs: int = 0) -> None:
        self.repo, self.failing_runs = repo, failing_runs
        self.turns: list[dict[str, str]] = []
        self.turns_run = 0
        self.real_run = review_loop.run_cmd
        origin = repo.parent / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        checked_git(repo, "remote", "add", "origin", str(origin))
        checked_git(repo, "push", "-q", "origin", BRANCH, "main")
        checked_git(repo, "fetch", "-q", "origin")
        self.pushed = checked_git(repo, "rev-parse", "HEAD")
        monkeypatch.setattr(review_loop, "run_cmd", self._run)
        monkeypatch.setattr(review_loop, "_run_resolver_agent", self._agent)
        monkeypatch.setattr(resolver_test_failure, "resolver_failure_loop", self._no_diagnosis)
        RESOLVER_PRE_PUSH_RUNS.clear()

    def _no_diagnosis(self, *_args: Any) -> Any:
        raise RuntimeError("no diagnosis in this test")

    def _run(self, args: list[str], *positional: Any, **options: Any) -> subprocess.CompletedProcess[str]:
        if args[0] != "uv":
            return self.real_run(args, *positional, **options)
        if args[-1] != "lint" and self.failing_runs:
            self.failing_runs -= 1
            return subprocess.CompletedProcess(
                args, 1, f"FAILED {GUARDED}::test_first - KeyError\n1 failed in 0.1s", ""
            )
        return subprocess.CompletedProcess(args, 0, "1 passed in 0.1s", "")

    def _agent(self, *_args: Any) -> list[dict[str, Any]]:
        _write(self.repo, self.turns[self.turns_run])
        self.turns_run += 1
        return [{"id": "R1-F1", "disposition": "applied", "rejection_reason": None}]

    def _result_file(self) -> Path:
        finding = {"id": "R1-F1", "severity": "nit", "path": STORE, "line": 1, "summary": "wrong key"}
        result_file = self.repo.parent / "result.json"
        result_file.write_text(
            json.dumps({"iteration": 1, "findings": [finding], "touch_set": list(TOUCH_SET)}), encoding="utf-8"
        )
        return result_file

    def resolve(self, *turns: dict[str, str]) -> dict[str, Any]:
        self.turns, self.turns_run = list(turns), 0
        result_file = self._result_file()
        args = argparse.Namespace(
            findings_file=str(result_file),
            result_file=str(result_file),
            iteration=1,
            dry_run=False,
            target=BRANCH,
            json=False,
            targeted_review_tests=True,
        )
        with pytest.raises(SystemExit):
            review_loop._run_resolver_mode(args, str(self.repo), BRANCH, "fake-agent", "fake-model")
        assert self.turns_run == len(turns)
        return json.loads(result_file.read_text(encoding="utf-8"))

    def check_saved_fix(self) -> dict[str, Any]:
        result_file = self._result_file()
        transport = [f"--findings-file={result_file}", f"--result-file={result_file}"]
        with pytest.raises(SystemExit):
            saved_fix_check.main([BRANCH, "fake-agent", "fake-model", *transport, "--target-worktree", str(self.repo)])
        return json.loads(result_file.read_text(encoding="utf-8"))

    def assert_refused(self, outcome: dict[str, Any], head_before: str) -> None:
        assert "weakened_test_violation: " in outcome["error"]
        assert checked_git(self.repo, "rev-parse", "HEAD") == head_before
        assert checked_git(self.repo, "ls-remote", "origin", BRANCH).split()[0] == self.pushed


REPAIRED = {GUARDED: _repaired(ACCEPTED["fixture-data"])}
WEAKENED = {GUARDED: _repaired(REFUSED["assert-removed"][0])}


def test_a_later_pass_that_weakens_the_repaired_test_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = _ContainerRun(_repo(tmp_path), monkeypatch)

    first = container.resolve(REPAIRED)
    assert first["error"] is None and first["head_sha"] != container.pushed

    container.assert_refused(container.resolve(WEAKENED), first["head_sha"])


def test_a_repair_turn_that_weakens_the_test_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    container = _ContainerRun(_repo(tmp_path), monkeypatch, failing_runs=1)

    outcome = container.resolve({STORE: "def title_of(row):\n    return None\n"}, WEAKENED)

    container.assert_refused(outcome, container.pushed)


def test_a_saved_fix_that_weakens_the_test_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_git_global_config(monkeypatch, tmp_path / "git-global")
    container = _ContainerRun(_repo(tmp_path), monkeypatch)
    _write(container.repo, WEAKENED)

    container.assert_refused(container.check_saved_fix(), container.pushed)
