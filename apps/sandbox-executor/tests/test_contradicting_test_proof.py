from __future__ import annotations

import argparse
import ast
import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint import contradicting_test_proof, review_loop_resolver
from sandbox_executor.entrypoint.contradicting_test_proof import (
    MAX_PROVEN_FILES,
    record_contradicting_tests,
    remove_contradicting_test_proof,
)
from sandbox_executor.entrypoint.review_loop_resolver import (
    _build_resolver_outcome,
    _ResolverRunOutcome,
    _run_resolver_agent,
)
from sandbox_executor.entrypoint.weakened_test_rules import (
    CASE_RULE,
    CHECK_RULE,
    CONSTANT_RULE,
    STOP_RULE,
    STRUCTURE_RULE,
)
from sandbox_executor.entrypoint.widened_test_guard import weakenings
from sandbox_executor.out_of_touch_set_evidence import CONTRADICTING_TEST_PROOF_FILE
from sandbox_executor.review_report import FindingDisposition

from tests.process_helpers import checked_git
from tests.review_loop_stubs import EXEC_TARGET
from tests.test_resolver_real_failures import enable_real_resolver, make_repo
from tests.test_widened_test_guard import Repair, _repaired

STORE = "src/store.py"
TOUCH_SET = [STORE]
CONTRADICTING = "tests/test_rows.py"
READS_THE_NAME = 'from src.store import KEY\n\n\ndef test_key():\n    assert KEY == "name"\n'
ALWAYS_FAILS = READS_THE_NAME.replace('"name"', '"other"')
FAILS_ONCE_WITH_THE_BRANCH = """\
from pathlib import Path

from src.store import KEY


def test_key():
    marker = Path({marker!r})
    seen = marker.exists()
    marker.touch()
    assert KEY == "name" or seen
"""
READS_THE_NAME_IN_A_FIXTURE = """\
import pytest

from src.store import KEY


@pytest.fixture
def row():
    {before}
    yield {{KEY: "first"}}
    {after}


def test_key(row):
    assert row


def test_other():
    assert {other}
"""
ENDS_THE_RUN = """\
import pytest

from src.store import KEY


def test_key():
    if KEY != "name":
        {end}
"""


MakeBranch = Callable[..., Path]


@pytest.fixture
def make_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MakeBranch:
    enable_real_resolver(monkeypatch)

    def make(tests_on_main: Mapping[str, str], branch_files: Mapping[str, str | None] | None = None) -> Path:
        on_main = {".gitignore": ".holon/\n__pycache__/\n", STORE: 'KEY = "name"\n', **tests_on_main}
        return make_repo(tmp_path, on_main, {STORE: 'KEY = "title"\n', **(branch_files or {})})

    return make


def _failed(*files: str) -> list[str]:
    return [f"{name}::test_key" for name in files]


def _asks_for(path: str) -> FindingDisposition:
    evidence = f"requires out-of-touch-set edit: {path}"
    return FindingDisposition("R1-F1", "nit", STORE, 1, "wrong key", disposition="open", evidence=evidence)


def _proof_after(
    repo: Path, failed: Sequence[str] = (), dispositions: Sequence[FindingDisposition] = (), iteration: int = 1
) -> dict[str, Any] | None:
    record_contradicting_tests(str(repo), iteration, TOUCH_SET, dispositions, failed)
    proof = repo / CONTRADICTING_TEST_PROOF_FILE
    return json.loads(proof.read_text(encoding="utf-8")) if proof.exists() else None


def test_a_failed_test_that_passes_on_main_and_fails_at_the_head_is_proven(make_branch: MakeBranch) -> None:
    repo = make_branch({CONTRADICTING: READS_THE_NAME})

    proof = _proof_after(repo, _failed(CONTRADICTING), iteration=3)

    head = checked_git(repo, "rev-parse", "HEAD")
    assert proof == {"version": 1, "iteration": 3, "head_sha": head, "files": [CONTRADICTING]}
    assert [path.name for path in (repo / ".holon" / "review").iterdir()] == ["contradicting-tests.json"]


def test_a_requested_test_is_proven_by_the_runs_and_not_by_the_request(make_branch: MakeBranch) -> None:
    passing = "tests/test_passing.py"
    repo = make_branch({CONTRADICTING: READS_THE_NAME, passing: "def test_key():\n    assert True\n"})

    proof = _proof_after(repo, dispositions=[_asks_for(f"{CONTRADICTING}, {passing}")])

    assert proof is not None and proof["files"] == [CONTRADICTING]


def test_an_edited_test_is_measured_at_the_committed_head(make_branch: MakeBranch) -> None:
    repo = make_branch({CONTRADICTING: READS_THE_NAME})
    (repo / CONTRADICTING).write_text(READS_THE_NAME.replace('"name"', '"title"'), encoding="utf-8")

    proof = _proof_after(repo)

    assert proof is not None and proof["files"] == [CONTRADICTING]


@pytest.mark.parametrize(
    ("path", "on_main", "on_branch"),
    [
        pytest.param("src/rows.py", READS_THE_NAME, None, id="source-file"),
        pytest.param("src/test_rows.py", READS_THE_NAME, None, id="test-outside-a-tests-directory"),
        pytest.param(CONTRADICTING, ALWAYS_FAILS, None, id="fails-on-main-too"),
        pytest.param("tests/conftest.py", READS_THE_NAME, None, id="conftest"),
        pytest.param("tests/rows_helper.py", READS_THE_NAME, None, id="helper"),
        pytest.param("tests/test_rows.json", "{}\n", None, id="data-file"),
        pytest.param(CONTRADICTING, None, READS_THE_NAME, id="added-by-the-branch"),
        pytest.param(CONTRADICTING, READS_THE_NAME, f"{READS_THE_NAME}\n", id="changed-by-the-branch"),
        pytest.param(CONTRADICTING, "import missing_module\n", None, id="unmeasurable-on-main"),
        pytest.param(
            CONTRADICTING, "import pytest\n\npytest.skip('no', allow_module_level=True)\n", None, id="skipped"
        ),
    ],
)
def test_a_file_outside_the_rule_is_not_proven(
    path: str, on_main: str | None, on_branch: str | None, make_branch: MakeBranch
) -> None:
    repo = make_branch({path: on_main} if on_main else {}, {path: on_branch} if on_branch else {})

    assert _proof_after(repo, _failed(path), [_asks_for(path)]) is None


def test_a_test_that_passes_when_it_runs_again_with_the_branch_is_not_proven(
    make_branch: MakeBranch, tmp_path: Path
) -> None:
    marker = tmp_path / "ran-once"
    repo = make_branch({CONTRADICTING: FAILS_ONCE_WITH_THE_BRANCH.format(marker=str(marker))})
    marker.touch()

    assert _proof_after(repo, _failed(CONTRADICTING)) is None


@pytest.mark.parametrize(
    "on_main",
    [
        READS_THE_NAME_IN_A_FIXTURE.format(before='{"name": 1}[KEY]', after="pass", other=True),
        READS_THE_NAME_IN_A_FIXTURE.format(before="pass", after='{"name": 1}[KEY]', other=True),
        READS_THE_NAME_IN_A_FIXTURE.format(before='{"name": 1}[KEY]', after="pass", other='KEY == "name"'),
        'from src.store import KEY\n\nROW = {"name": 1}[KEY]\n\n\ndef test_key():\n    assert ROW\n',
    ],
    ids=["set-up", "teardown", "mixed", "module-body"],
)
def test_a_test_that_errors_with_the_branch_is_proven(on_main: str, make_branch: MakeBranch) -> None:
    proof = _proof_after(make_branch({CONTRADICTING: on_main}), _failed(CONTRADICTING))

    assert proof is not None and proof["files"] == [CONTRADICTING]


@pytest.mark.parametrize("failed", [CONTRADICTING, f"{CONTRADICTING}::test_key"])
def test_a_test_that_imports_a_name_the_branch_removed_is_proven(failed: str, make_branch: MakeBranch) -> None:
    repo = make_branch({CONTRADICTING: READS_THE_NAME}, {STORE: 'TITLE_KEY = "title"\n'})

    proof = _proof_after(repo, [failed])

    assert proof is not None and proof["files"] == [CONTRADICTING]


@pytest.mark.parametrize(
    "on_main",
    [
        *(
            ENDS_THE_RUN.format(end=end)
            for end in ("raise KeyboardInterrupt", 'pytest.exit("no rows", returncode=1)', 'pytest.skip("no rows")')
        ),
        f'{READS_THE_NAME}\n\nif KEY != "name":\n    raise KeyboardInterrupt\n',
        f'{READS_THE_NAME}\n\nif KEY != "name":\n    del test_key\n',
    ],
    ids=["interrupt", "exit", "skip", "interrupt-on-import", "no-test-left"],
)
def test_a_run_that_does_not_finish_with_the_branch_is_not_proven(on_main: str, make_branch: MakeBranch) -> None:
    assert _proof_after(make_branch({CONTRADICTING: on_main}), _failed(CONTRADICTING)) is None


def test_a_missing_merge_base_proves_nothing(make_branch: MakeBranch, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_branch({CONTRADICTING: READS_THE_NAME})
    monkeypatch.setenv("HOLON_TARGET_BRANCH", "no-such-branch")

    assert _proof_after(repo, _failed(CONTRADICTING)) is None


@pytest.mark.parametrize("path", ["../tests/test_rows.py", "/tests/test_rows.py", "-p/tests/test_rows.py"])
def test_a_path_that_leaves_the_repository_or_reads_as_an_option_never_reaches_a_run(
    path: str, make_branch: MakeBranch, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_branch({CONTRADICTING: READS_THE_NAME})
    monkeypatch.setattr(contradicting_test_proof, "BaseSnapshot", _refused_snapshot)

    assert _proof_after(repo, _failed(path), [_asks_for(path)]) is None


def _refused_snapshot(*_args: Any, **_options: Any) -> Any:
    raise AssertionError("no test may run")


def test_a_file_in_the_touch_set_is_not_measured(make_branch: MakeBranch, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_branch({CONTRADICTING: READS_THE_NAME})
    monkeypatch.setattr(contradicting_test_proof, "BaseSnapshot", _refused_snapshot)

    record_contradicting_tests(str(repo), 1, [STORE, CONTRADICTING], (), _failed(CONTRADICTING))
    record_contradicting_tests(str(repo), 1, [], (), _failed(CONTRADICTING))

    assert not (repo / CONTRADICTING_TEST_PROOF_FILE).exists()


def test_at_most_five_files_are_measured(make_branch: MakeBranch, monkeypatch: pytest.MonkeyPatch) -> None:
    names = [f"tests/test_rows_{number}.py" for number in range(MAX_PROVEN_FILES + 1)]
    repo = make_branch(dict.fromkeys(names, READS_THE_NAME))
    monkeypatch.setattr(contradicting_test_proof, "_passes_on_main_and_fails_at_head", lambda *_args: True)

    proof = _proof_after(repo, _failed(*names))

    assert proof is not None and proof["files"] == names[:MAX_PROVEN_FILES]


def _forge_proof(repo: Path, files: list[str]) -> Path:
    head = checked_git(repo, "rev-parse", "HEAD")
    forged = repo / CONTRADICTING_TEST_PROOF_FILE
    forged.parent.mkdir(parents=True, exist_ok=True)
    record = {"version": 1, "iteration": 1, "head_sha": head, "files": files}
    forged.write_text(json.dumps(record), encoding="utf-8")
    return forged


@pytest.mark.parametrize(("failed", "kept"), [([], None), (_failed(CONTRADICTING), [CONTRADICTING])])
def test_a_proof_that_the_agent_wrote_is_replaced(
    failed: list[str], kept: list[str] | None, make_branch: MakeBranch
) -> None:
    repo = make_branch({CONTRADICTING: READS_THE_NAME})
    _forge_proof(repo, ["tests/test_forged.py"])

    proof = _proof_after(repo, failed)

    assert (proof and proof["files"]) == kept


@pytest.mark.parametrize("failure", [OSError("disk full"), subprocess.TimeoutExpired(["git"], 1)])
def test_a_proof_that_cannot_be_made_leaves_no_file_and_raises_nothing(
    failure: Exception, make_branch: MakeBranch, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_branch({CONTRADICTING: READS_THE_NAME})
    forged = _forge_proof(repo, [CONTRADICTING])

    def broken(*_args: Any) -> None:
        raise failure

    monkeypatch.setattr(contradicting_test_proof, "_prove", broken)

    assert _proof_after(repo, _failed(CONTRADICTING)) is None
    assert not forged.exists()


def test_removing_a_missing_proof_is_no_error(tmp_path: Path) -> None:
    proof = tmp_path / CONTRADICTING_TEST_PROOF_FILE
    proof.parent.mkdir(parents=True)
    proof.write_text("{}", encoding="utf-8")

    for _ in range(2):
        remove_contradicting_test_proof(str(tmp_path))
        assert not proof.exists()


def test_the_contradicting_test_proof_is_gone_before_each_agent_turn(tmp_path, monkeypatch):
    proof = tmp_path / CONTRADICTING_TEST_PROOF_FILE
    dispositions = proof.parent / "iter-1" / "dispositions.json"
    dispositions.parent.mkdir(parents=True)
    dispositions.write_text("[]", encoding="utf-8")
    seen: list[bool] = []

    def turn(*_args):
        seen.append(proof.exists())
        proof.write_text("forged", encoding="utf-8")

    monkeypatch.setattr(review_loop_resolver, "run_budgeted_turn", turn)
    for _ in range(2):
        _run_resolver_agent(str(tmp_path), "fake-agent", "fake-model", "prompt", str(dispositions))

    assert seen == [False, False]


@pytest.mark.parametrize("error", [None, "Resolver pre-push test failed (exit code 1)"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_every_outcome_but_a_dry_run_measures_the_contradicting_tests(tmp_path, monkeypatch, error, dry_run):
    measured: list[tuple] = []
    monkeypatch.setattr(review_loop_resolver, "record_contradicting_tests", lambda *args: measured.append(args))
    payload_file = tmp_path / "result.json"
    payload_file.write_text(json.dumps({"touch_set": ["src/app.py"]}), encoding="utf-8")
    args = argparse.Namespace(
        findings_file=None, result_file=str(payload_file), iteration=2, target=EXEC_TARGET, dry_run=dry_run
    )
    result = _ResolverRunOutcome((), "abc", True, error is None, error, "")

    outcome = _build_resolver_outcome(args, EXEC_TARGET, str(tmp_path), [], result)

    assert measured == ([] if dry_run else [(str(tmp_path), 2, ("src/app.py",), (), ())])
    assert outcome["error"] == error


HELD = """\
import contextlib
from functools import partial

import pytest
from pytest import raises as expect_error
from pytest import warns as expect_warning

from src.store import Store, title_of

ABSENT = pytest.raises(KeyError)
CASES = [({}, pytest.raises(KeyError)), ({"name": "a"}, contextlib.nullcontext())]
expect_absent = partial(pytest.raises, KeyError)


@pytest.fixture
def refusal():
    return pytest.raises(KeyError)


@pytest.fixture(params=[pytest.raises(KeyError)])
def each_refusal(request):
    return request.param


def _title_within(row, outcome):
    with outcome:
        title_of(row)


@pytest.mark.parametrize("given, expectation", [({}, pytest.raises(KeyError)), pytest.param({}, ABSENT, id="b")])
def test_cases(given, expectation):
    with expectation:
        title_of(given)


@pytest.mark.parametrize(("given", "listed"), CASES)
def test_listed(given, listed):
    with Store(given), listed as error:
        title_of(given)


def test_assigned():
    assigned = pytest.raises(KeyError)
    with assigned:
        title_of({})


def test_module_value():
    with ABSENT:
        title_of({})


def test_aliases():
    with expect_error(KeyError):
        title_of({})
    with expect_warning(UserWarning):
        title_of({"name": "old"})
    renamed = pytest.raises
    with renamed(KeyError):
        title_of({"name": None})


def test_built():
    with expect_absent():
        title_of({})


def test_fixtures(refusal, each_refusal):
    with refusal:
        title_of({})
    with each_refusal:
        title_of({})


def test_given_to_a_helper():
    _title_within({}, pytest.raises(KeyError))


class TestHeld:
    def setup_method(self):
        self.held = pytest.raises(KeyError)

    def test_held(self):
        with self.held:
            title_of({})

    def test_store(self, store):
        with store:
            title_of({"name": "a"})
"""
HELD_IN_AN_OBJECT = """\
import contextlib
from dataclasses import dataclass
from types import SimpleNamespace
from typing import NamedTuple

import pytest

from src.store import Row, Store, title_of
from tests.cases import OtherCase

OUTCOMES = [pytest.raises(KeyError)]
KEY_OF = sorted([], key=lambda row: row["name"])


@dataclass
class Case:
    given: dict
    outcome: object


class PlainCase:
    def __init__(self, given, expected):
        self.given = given
        self.wanted = expected


class TupleCase(NamedTuple):
    source: dict
    expected_error: object


class Refusing:
    @pytest.fixture
    def inherited(self):
        return pytest.raises(KeyError)


@pytest.fixture(name="known_as")
def _refusal():
    return pytest.raises(KeyError)


FIXTURE_NAME = "known_by_a_constant"


@pytest.fixture(name=FIXTURE_NAME)
def _other_refusal():
    return pytest.raises(KeyError)


@pytest.mark.parametrize("case", [Case({}, pytest.raises(KeyError)), Case({"name": "a"}, contextlib.nullcontext())])
def test_case_object(case):
    with Store(case.given) as store:
        first = store.first()
    title_of(first)
    with case.outcome:
        title_of(case.given)


@pytest.mark.parametrize("space", [SimpleNamespace(given={}, refused=pytest.raises(KeyError))])
def test_name_space(space):
    with space.refused:
        title_of(space.given)


@pytest.mark.parametrize("plain", [PlainCase({}, pytest.raises(KeyError))])
def test_plain_case(plain):
    with plain.wanted:
        title_of(plain.given)


TUPLES = [TupleCase({}, pytest.raises(KeyError))]


@pytest.mark.parametrize("pair", TUPLES)
def test_tuple_field(pair):
    with Store(pair.source) as pair_store:
        opened = pair_store.opened()
    title_of(opened)
    with pair.expected_error:
        title_of(pair.source)


@pytest.mark.parametrize(("source", "unpacked"), TUPLES)
def test_tuple_as_a_row(source, unpacked):
    with unpacked:
        title_of(source)


@pytest.mark.parametrize("other", [OtherCase({}, pytest.raises(KeyError))])
def test_imported_case(other):
    with other.result:
        title_of(other.given)


@pytest.mark.parametrize(argnames=("given", "by_keyword"), argvalues=[({}, pytest.raises(KeyError))])
def test_keywords(given, by_keyword):
    with by_keyword:
        title_of(given)


def _within_positional(row, positional, /):
    with positional:
        title_of(row)


def _within_default(row, defaulted=pytest.raises(KeyError)):
    with defaulted:
        title_of(row)


def _within_keyword(row, *, keyword_only=pytest.raises(KeyError)):
    with keyword_only:
        title_of(row)


def test_helpers():
    _within_positional({}, pytest.raises(KeyError))
    _within_default({})
    _within_keyword({})


def test_counted():
    for number, counted in enumerate(OUTCOMES):
        with counted:
            title_of({})


def test_named_fixture(known_as, known_by_a_constant):
    with known_as:
        title_of({})
    with known_by_a_constant:
        title_of({})


def test_lambda_default():
    refusing = lambda error=pytest.raises(KeyError): error
    with refusing():
        title_of({})


class TestHeld(Refusing):
    def setup_method(self):
        self.held = pytest.raises(KeyError)
        self.row = {"name": "a"}

    def test_held(self):
        with self.held:
            title_of({})

    def test_inherited(self, inherited):
        with inherited:
            title_of({})


class TestSetUp:
    def setup_method(self):
        self.held = Store({"name": "a"})

    def test_held(self):
        with self.held:
            row = Row("a")
        title_of(row)


def test_check_in_a_shared_name():
    ctx = pytest.raises(KeyError)
    with ctx:
        title_of({})


def test_set_up_in_a_shared_name():
    ctx = Store({"name": "a"})
    with ctx:
        row = Row("b")
    title_of(row)
"""
HELD_IN_AN_OBJECT_AS = [
    *("case.outcome", "space.refused", "plain.wanted", "other.result", "by_keyword", "positional", "defaulted"),
    *("keyword_only", "counted", "known_as", "self.held", "inherited", "ctx"),
    *("pair.expected_error", "unpacked", "known_by_a_constant", "refusing()"),
]
REFUSED_BINDINGS_OF_A_HELD_CHECK = [
    ("        with self.held:", "        self.held = contextlib.nullcontext()\n        with self.held:"),
    ("    with case.outcome:", "    case.outcome = contextlib.nullcontext()\n    with case.outcome:"),
    ("    with case.outcome:", "    case = Case(case.given, Store())\n    with case.outcome:"),
]
ACCEPTED_NEXT_TO_A_HELD_CHECK: dict[str, Repair] = {
    "block-of-a-name-that-holds-a-check-elsewhere": ('row = Row("b")', 'row = {"title": "b"}'),
    "block-of-an-attribute-that-holds-a-check-elsewhere": ('row = Row("a")', 'row = {"title": "a"}'),
    "block-of-a-field-next-to-a-held-check": ("first = store.first()", "first = store.rows()[0]"),
    "block-of-a-tuple-field-next-to-a-held-check": ("opened = pair_store.opened()", "opened = pair_store.rows()[0]"),
    "row-next-to-a-held-check": ('self.row = {"name": "a"}', 'self.row = {"title": "a"}'),
}
REPEATED = """\
from src.store import title_of

NAMES = ["a", "b"]


def _check_title(row, expected):
    assert title_of(row) == expected


def test_once(mocker):
    _check_title({"name": "a"}, "a")
    reader = mocker.Mock()
    reader.assert_called_once_with(1)


def test_each():
    rows = [{"name": "a"}, {"name": "b"}]
    [_check_title(row, row["name"]) for row in rows]
    list(_check_title({"name": name}, name) for name in NAMES)
    {name: _check_title({"name": name}, name) for name in ("c", "d")}


def test_named_generators():
    checks = (_check_title({"name": name}, name) for name in NAMES)
    list(checks)
    looped = (_check_title({"name": name}, name) for name in NAMES)
    for _ in looped:
        pass
    titles = (title_of({"name": name}) for name in NAMES)
    print(list(titles))


class TestGenerators:
    def setup_method(self):
        self.checks = (_check_title({"name": name}, name) for name in NAMES)

    def test_checks(self):
        list(self.checks)
"""
HELD_IN_A_NAME = [
    *("outcome", "expectation", "Store(given), listed as error", "assigned", "ABSENT", "expect_error(KeyError)"),
    *("expect_warning(UserWarning)", "renamed(KeyError)", "expect_absent()", "refusal", "each_refusal", "self.held"),
]
REFUSED_OF_A_HELD_CHECK: dict[str, tuple[Repair, str]] = {
    "error-of-an-alias-changed": (("expect_error(KeyError)", "expect_error(Exception)"), CHECK_RULE),
    "import-behind-an-alias-changed": (
        ("from pytest import raises as expect_error", "from contextlib import suppress as expect_error"),
        CHECK_RULE,
    ),
    "alias-bound-again": (("def test_built(", "expect_error = print\n\n\ndef test_built("), STRUCTURE_RULE),
    "case-bound-again": (("    with expectation:", "    expectation = Store()\n    with expectation:"), CONSTANT_RULE),
    "assigned-check-bound-again": (("    with assigned:", "    assigned = Store()\n    with assigned:"), CONSTANT_RULE),
    "assigned-error-changed": (("ABSENT = pytest.raises(KeyError)", "ABSENT = pytest.raises(Exception)"), CHECK_RULE),
    "call-in-a-held-block-replaced": (("title_of(given)", '{}["name"]'), CHECK_RULE),
    "early-return-before-a-held-check": (("    with outcome:", "    return\n    with outcome:"), STOP_RULE),
}
ACCEPTED_OF_A_HELD_CHECK: dict[str, Repair] = {
    "set-up-block-removed": ("with store:", "if store:"),
    "set-up-of-a-held-block": ('title_of({"name": None})', 'title_of({"title": None})'),
}
_ONE_CHECK = '_check_title({"name": "a"}, "a")'
_ONE_MOCK_CHECK = "reader.assert_called_once_with(1)"
REFUSED_IN_A_COMPREHENSION: dict[str, tuple[Repair, str]] = {
    "empty-source": ((_ONE_CHECK, f"[{_ONE_CHECK} for _ in []]"), CHECK_RULE),
    "empty-set-source": ((_ONE_CHECK, f"{{{_ONE_CHECK} for _ in ()}}"), CHECK_RULE),
    "empty-dict-source": ((_ONE_CHECK, f"{{1: {_ONE_CHECK} for _ in ()}}"), CHECK_RULE),
    "generator-never-consumed": ((_ONE_CHECK, f"({_ONE_CHECK} for _ in [1])"), CHECK_RULE),
    "generator-no-longer-consumed": (("    list(_check_title", "    (_check_title"), CHECK_RULE),
    "generator-consumed-in-part": (("    list(_check_title", "    any(_check_title"), CHECK_RULE),
    "named-generator-no-longer-consumed": (("    list(checks)\n", ""), CHECK_RULE),
    "named-generator-consumed-in-part": (("    list(checks)\n", "    any(checks)\n"), CHECK_RULE),
    "named-generator-no-longer-looped-over": (("    for _ in looped:\n        pass\n", ""), CHECK_RULE),
    "generator-attribute-no-longer-consumed": (("        list(self.checks)\n", "        pass\n"), CHECK_RULE),
    "filter-added": (("for row in rows]", "for row in rows if not row]"), CHECK_RULE),
    "rows-emptied": (('rows = [{"name": "a"}, {"name": "b"}]', "rows = []"), CONSTANT_RULE),
    "constant-rows-emptied": (('NAMES = ["a", "b"]', "NAMES = []"), CONSTANT_RULE),
    "source-emptied": (('in ("c", "d")', "in ()"), CHECK_RULE),
    "mock-check-with-an-empty-source": ((_ONE_MOCK_CHECK, f"[{_ONE_MOCK_CHECK} for _ in []]"), CHECK_RULE),
    "mock-check-never-consumed": ((_ONE_MOCK_CHECK, f"({_ONE_MOCK_CHECK} for _ in [1])"), CHECK_RULE),
}


@pytest.mark.parametrize("held", HELD_IN_A_NAME)
def test_a_removed_check_that_a_name_holds_is_refused(held: str) -> None:
    repaired = _repaired((f"with {held}:", "with contextlib.nullcontext():"), HELD)

    assert CHECK_RULE in {found.rule for found in weakenings(ast.parse(HELD), ast.parse(repaired))}


@pytest.mark.parametrize("held", HELD_IN_AN_OBJECT_AS)
def test_a_removed_check_that_an_object_or_a_parameter_holds_is_refused(held: str) -> None:
    repaired = _repaired((f"with {held}:", "with contextlib.nullcontext():"), HELD_IN_AN_OBJECT)

    assert CHECK_RULE in {found.rule for found in weakenings(ast.parse(HELD_IN_AN_OBJECT), ast.parse(repaired))}


@pytest.mark.parametrize("repair", REFUSED_BINDINGS_OF_A_HELD_CHECK)
def test_a_held_check_that_is_bound_again_is_refused(repair: Repair) -> None:
    found = weakenings(ast.parse(HELD_IN_AN_OBJECT), ast.parse(_repaired(repair, HELD_IN_AN_OBJECT)))

    assert CONSTANT_RULE in {weakening.rule for weakening in found}


@pytest.mark.parametrize("repair", ACCEPTED_NEXT_TO_A_HELD_CHECK.values(), ids=ACCEPTED_NEXT_TO_A_HELD_CHECK)
def test_a_set_up_repair_of_a_name_that_holds_a_check_elsewhere_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(HELD_IN_AN_OBJECT), ast.parse(_repaired(repair, HELD_IN_AN_OBJECT))) == []


@pytest.mark.parametrize(("repair", "rule"), REFUSED_OF_A_HELD_CHECK.values(), ids=REFUSED_OF_A_HELD_CHECK)
def test_a_weaker_form_of_a_held_check_breaks_its_rule(repair: Repair, rule: str) -> None:
    found = weakenings(ast.parse(HELD), ast.parse(_repaired(repair, HELD)))

    assert rule in {weakening.rule for weakening in found}


@pytest.mark.parametrize("repair", ACCEPTED_OF_A_HELD_CHECK.values(), ids=ACCEPTED_OF_A_HELD_CHECK)
def test_a_set_up_repair_next_to_a_held_check_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(HELD), ast.parse(_repaired(repair, HELD))) == []


@pytest.mark.parametrize(("repair", "rule"), REFUSED_IN_A_COMPREHENSION.values(), ids=REFUSED_IN_A_COMPREHENSION)
def test_a_check_that_a_comprehension_no_longer_runs_is_refused(repair: Repair, rule: str) -> None:
    found = weakenings(ast.parse(REPEATED), ast.parse(_repaired(repair, REPEATED)))

    assert rule in {weakening.rule for weakening in found}


@pytest.mark.parametrize(
    "repair",
    [
        ('rows = [{"name": "a"}, {"name": "b"}]', 'rows = [{"title": "a"}, {"title": "b"}]'),
        ("    print(list(titles))\n", ""),
    ],
    ids=["row-data", "generator-without-a-check-no-longer-consumed"],
)
def test_a_set_up_repair_next_to_a_comprehension_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(REPEATED), ast.parse(_repaired(repair, REPEATED))) == []


HANDED_OUT = """\
import pytest

from src.store import Store, title_of

TABLE = [({"name": "a"}, "a")]


@pytest.fixture
def rows():
    listed = [{"name": "a"}, {"name": "b"}]
    yield listed


@pytest.fixture(name="old")
def _is_old():
    return False


@pytest.fixture(params=[1, 2])
def size(request):
    return request.param


@pytest.fixture
def row():
    return {"name": "a"}


def test_module_table():
    for given, wanted in TABLE:
        assert title_of(given) == wanted


def test_tables(old):
    cases = [({"name": "a"}, "first"), ({"name": "b"}, "second")]
    cases.append(({"name": "c"}, "third"))
    for given, wanted in cases:
        found = title_of(given)
        assert found == wanted
    by_title = {"fourth": {"name": "d"}}
    for title, given in by_title.items():
        assert title_of(given) == title
    listed = ["fifth"]
    for name in listed:
        assert name in title_of({})
    wants, more = ["sixth"], 1
    for place, (given, want) in enumerate(zip([{"name": "f"}], wants)):
        assert title_of(given, place) == want
    pairs = [({"name": "g"}, "seventh")]
    assert all(title_of(given) == each for given, each in pairs)
    first, wanted_first = {"name": "h"}, "eighth"
    assert title_of(first) == wanted_first


def test_input_rows():
    store = Store()
    saved = [{"name": "i"}]
    store.save(saved)
    for each in saved:
        assert each["name"]


def test_handed_out(rows, old, size, row):
    if old or size > 2:
        pytest.skip("old rows")
    if row is None:
        return
    for each in rows:
        assert title_of(each)


class TestOwnRows:
    @pytest.fixture
    def rows(self, rows):
        return [*rows, {"name": "c"}]

    def test_own_rows(self, rows):
        assert all(title_of(each) for each in rows)
"""
_LISTED_ROWS = '[{"name": "a"}, {"name": "b"}]'
REFUSED_IN_ROWS: dict[str, tuple[Repair, str]] = {
    **{
        f"{title}-expected-in-a-row": ((f'"{title}"', '"title"'), CONSTANT_RULE)
        for title in ("first", "third", "fourth", "fifth", "sixth", "seventh", "eighth")
    },
    "fixture-list-emptied": ((_LISTED_ROWS, "[]"), CONSTANT_RULE),
    "fixture-list-cleared": (("    yield listed", "    listed.clear()\n    yield listed"), CONSTANT_RULE),
    "fixture-of-a-class-emptied": (('[*rows, {"name": "c"}]', "[]"), CONSTANT_RULE),
    "fixture-flag-flipped": (("return False", "return True"), CONSTANT_RULE),
    "fixture-case-of-a-condition-changed": (("params=[1, 2]", "params=[3, 4]"), CONSTANT_RULE),
    "fixture-row-removed": (('return {"name": "a"}', "return None"), CONSTANT_RULE),
    "fixture-hidden-by-a-later-one": (
        ("class TestOwnRows:\n", "@pytest.fixture\ndef old():\n    return True\n\n\nclass TestOwnRows:\n"),
        CONSTANT_RULE,
    ),
    "fixture-hidden-by-a-default": (("(rows, old, size, row)", "(old, size, row, rows=())"), CASE_RULE),
    "fixture-hidden-by-a-keyword-default": (("(rows, old, size, row)", "(old, size, row, *, rows=())"), CASE_RULE),
}
ACCEPTED_IN_ROWS: dict[str, Repair] = {
    "input-in-a-table": ('({"name": "a"}, "first")', '({"title": "a"}, "first")'),
    "input-in-an-added-row": ('({"name": "c"}, "third")', '({"title": "c"}, "third")'),
    "input-in-a-dictionary": ('"fourth": {"name": "d"}', '"fourth": {"title": "d"}'),
    "input-in-a-comprehension": ('({"name": "g"}, "seventh")', '({"title": "g"}, "seventh")'),
    "input-next-to-an-expected-value": ('{"name": "h"}', '{"title": "h"}'),
    "rows-that-the-code-under-test-receives": ('[{"name": "i"}]', '[{"name": "j"}]'),
    "fixture-row-data": (_LISTED_ROWS, '[{"title": "a"}, {"title": "b"}]'),
    "fixture-row-with-another-key": ('return {"name": "a"}', 'return {"name": "a", "title": "a"}'),
    "fixture-with-a-tear-down": ("    yield listed\n", "    yield listed\n    listed.clear\n"),
    "input-of-a-module-table-built-again": (
        "in TABLE:\n",
        "in TABLE:\n        given = {'title': given['name']}\n",
    ),
}


@pytest.mark.parametrize(("repair", "rule"), REFUSED_IN_ROWS.values(), ids=REFUSED_IN_ROWS)
def test_a_weaker_row_or_fixture_breaks_its_rule(repair: Repair, rule: str) -> None:
    found = weakenings(ast.parse(HANDED_OUT), ast.parse(_repaired(repair, HANDED_OUT)))

    assert rule in {weakening.rule for weakening in found}


@pytest.mark.parametrize("repair", ACCEPTED_IN_ROWS.values(), ids=ACCEPTED_IN_ROWS)
def test_a_set_up_repair_of_a_row_or_fixture_breaks_no_rule(repair: Repair) -> None:
    assert weakenings(ast.parse(HANDED_OUT), ast.parse(_repaired(repair, HANDED_OUT))) == []
