from __future__ import annotations

from pathlib import Path

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.ci_failure_routing import FailedRun
from sandbox_executor.flow.review.timing_gate_sources import _dynamic_test_modules, _support_files
from sandbox_executor.flow.review.timing_gate_touch import (
    _GateReaders,
    _source_at,
    _timed_jobs,
    _UnreadableError,
)
from sandbox_executor.intent_prototype_imports import build_module_index, parse_source

from tests.flow.helpers import _git
from tests.flow.review.test_timing_gate_block import (
    ROLLUP,
    RUN_ID,
    WORKFLOW_PATH,
    TimedRunOnGitHub,
    commit_files,
    job_log,
    red_job,
    relative_error,
)

SHARD_JOB = "unit-shard (ubuntu-latest, shard 1 of 2)"
PLAIN_JOB = "plain-tests (ubuntu-latest)"
SHARD_WORKFLOW = """name: Unit
on: pull_request
jobs:
  unit-shard:
    name: unit-shard (${{ matrix.os }}, shard ${{ matrix.shard }} of 2)
    steps:
      - name: Run shard
        run: |
          python3 scripts/unit_test_shard.py --timings scripts/unit_test_timings.json
          uv run pytest
      - name: Timing gate
        run: python3 scripts/ci_timing_gate.py record
  unit:
    name: unit (ubuntu-latest)
    needs: unit-shard
  plain:
    name: plain-tests (ubuntu-latest)
    steps:
      - name: make things fast
        run: |
          # scripts/unit_test_shard.py scripts/unit_test_timings.json Makefile make
          echo "make unit"
          cmake --version && remake --version || true
          uv run pytest pkg/tests/test_plain.py
      - name: Timing gate
        run: python3 scripts/ci_timing_gate.py record
"""
GROWN_TEST = "pkg/tests/unit/test_grown.py"
DIRECT_HELPER = "pkg/tests/unit/direct_helper.py"
TRANSITIVE_HELPER = "pkg/tests/unit/transitive_helper.py"
CONFTEST = "pkg/tests/unit/conftest.py"
CONFTEST_HELPER = "pkg/tests/unit/conftest_helper.py"
UNRELATED_HELPER = "pkg/tests/other/unrelated_helper.py"
PLAIN_TEST = "pkg/tests/test_plain.py"
PLUGIN_HELPER = "pkg/tests/plugin_helper.py"
PLUGIN_TRANSITIVE = "pkg/tests/plugin_transitive.py"
DYNAMIC_HELPER = "pkg/tests/dynamic_helper.py"
SHARD_OFFENDER = "`tests.unit.test_grown.TestGrown::test_slow` 1.0 s -> 400.0 s"
PLAIN_OFFENDER = "`tests.test_plain.TestPlain::test_slow` 1.0 s -> 400.0 s"

BASE_FILES = {
    WORKFLOW_PATH: SHARD_WORKFLOW,
    "Makefile": "unit:\n\tuv run pytest\n",
    "scripts/unit_test_timings.json": '{"tests.unit.test_grown::test_slow": 1.0}\n',
    "scripts/unit_test_shard.py": "SHARDS = 2\n",
    "pkg/src/app.py": "VALUE = 1\n",
    GROWN_TEST: "from tests.unit.direct_helper import build\n",
    DIRECT_HELPER: "from tests.unit.transitive_helper import clock\ndef build(): ...\n",
    TRANSITIVE_HELPER: "def clock(): ...\n",
    CONFTEST: "from tests.unit.conftest_helper import fixture_value\n",
    CONFTEST_HELPER: "def fixture_value(): ...\n",
    UNRELATED_HELPER: "def unused(): ...\n",
    PLAIN_TEST: "def test_slow(): ...\n",
    PLUGIN_HELPER: "from tests.plugin_transitive import leaf\n",
    PLUGIN_TRANSITIVE: "def leaf(): ...\n",
    DYNAMIC_HELPER: "def loaded(): ...\n",
}


def _repo_with_change(
    repo: Path,
    changes: dict[str, str | None],
    base_overrides: dict[str, str] | None = None,
) -> tuple[FlowContext, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    files = {**BASE_FILES, **(base_overrides or {})}
    target = commit_files(repo, files, "target")
    _git(repo, "update-ref", "refs/remotes/origin/main", target)
    _git(repo, "checkout", "-q", "-b", "feature")
    for path, content in changes.items():
        file_path = repo / path
        if content is None:
            file_path.unlink()
        else:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "branch change")
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "holon-knowledge" / "ledger").mkdir(parents=True)
    return FlowContext(repo_dir=str(repo), execution_branch="I-1-x/P-1-A/E-1-A/_", agent="a", model="m"), head


def _shard_github(offender: str = SHARD_OFFENDER) -> TimedRunOnGitHub:
    return TimedRunOnGitHub(
        jobs={1: [red_job(SHARD_JOB, 1)], 2: [red_job(SHARD_JOB, 2)]},
        logs={
            "1": job_log(relative_error(1380, offender), job=SHARD_JOB),
            "2": job_log(relative_error(1320, offender), job=SHARD_JOB),
        },
    )


def _plain_github(offender: str = PLAIN_OFFENDER) -> TimedRunOnGitHub:
    return TimedRunOnGitHub(
        jobs={1: [red_job(PLAIN_JOB, 1)], 2: [red_job(PLAIN_JOB, 2)]},
        logs={
            "1": job_log(relative_error(1380, offender), job=PLAIN_JOB),
            "2": job_log(relative_error(1320, offender), job=PLAIN_JOB),
        },
    )


@pytest.mark.parametrize(
    ("changed_path", "expected_untouched"),
    [
        (DIRECT_HELPER, False),
        (TRANSITIVE_HELPER, False),
        (CONFTEST_HELPER, False),
        (UNRELATED_HELPER, True),
    ],
    ids=["direct-helper", "transitive-helper", "conftest-helper", "unrelated-helper"],
)
def test_grown_test_helpers_on_unnamed_shard_job(tmp_path: Path, changed_path: str, expected_untouched: bool) -> None:
    ctx, head = _repo_with_change(tmp_path / "repo", {changed_path: f"{BASE_FILES[changed_path]}# changed\n"})
    jobs = _timed_jobs(ctx, head, [FailedRun(ROLLUP, RUN_ID, "failure")], _GateReaders(_shard_github()))
    assert [job.untouched for job in jobs] == [expected_untouched]


@pytest.mark.parametrize(
    "changes",
    [
        {GROWN_TEST: None},
        {GROWN_TEST: None, "pkg/tests/unit/test_grown_renamed.py": BASE_FILES[GROWN_TEST]},
    ],
    ids=["deleted-grown-test", "renamed-grown-test"],
)
def test_deleting_or_renaming_grown_test_touches_shard_without_unreadable_error(
    tmp_path: Path, changes: dict[str, str | None]
) -> None:
    ctx, head = _repo_with_change(tmp_path / "repo", changes)
    jobs = _timed_jobs(ctx, head, [FailedRun(ROLLUP, RUN_ID, "failure")], _GateReaders(_shard_github()))
    assert [job.untouched for job in jobs] == [False]


@pytest.mark.parametrize("failures", [1, 2], ids=["recovers-on-second-read", "raises-after-two-reads"])
def test_unreadable_helper_of_grown_test_retries_and_raises(tmp_path: Path, failures: int) -> None:
    ctx, head = _repo_with_change(tmp_path / "repo", {UNRELATED_HELPER: "# changed\n"})
    remaining = failures

    def flaky_source(context: FlowContext, sha: str, path: str) -> str | None:
        nonlocal remaining
        if path == DIRECT_HELPER and remaining > 0:
            remaining -= 1
            return None
        return _source_at(context, sha, path)

    readers = _GateReaders(_shard_github(), source_at=flaky_source)
    if failures == 1:
        jobs = _timed_jobs(ctx, head, [FailedRun(ROLLUP, RUN_ID, "failure")], readers)
        assert [job.untouched for job in jobs] == [True]
    else:
        with pytest.raises(_UnreadableError):
            _timed_jobs(ctx, head, [FailedRun(ROLLUP, RUN_ID, "failure")], readers)


@pytest.mark.parametrize(
    "support_path",
    ["scripts/unit_test_timings.json", "scripts/unit_test_shard.py"],
    ids=["timings-json", "shard-script"],
)
def test_shard_support_files_touch_using_job_only(tmp_path: Path, support_path: str) -> None:
    ctx, head = _repo_with_change(tmp_path / "repo", {support_path: f"{BASE_FILES[support_path]} \n"})
    shard_jobs = _timed_jobs(ctx, head, [FailedRun(ROLLUP, RUN_ID, "failure")], _GateReaders(_shard_github()))
    plain_jobs = _timed_jobs(ctx, head, [FailedRun(PLAIN_JOB, RUN_ID, "failure")], _GateReaders(_plain_github()))
    assert [job.untouched for job in shard_jobs] == [False]
    assert [job.untouched for job in plain_jobs] == [True]


@pytest.mark.parametrize(
    ("job_block", "expected"),
    [
        ("    steps:\n      - run: make unit\n", {"Makefile"}),
        ("    steps:\n      - name: Run\n        run: |\n          CI=1 make unit\n", {"Makefile"}),
        ("    steps:\n      - name: Check\n        run: cat Makefile\n", {"Makefile"}),
        ("    steps:\n      - name: make things fast\n        run: pytest\n", set()),
        (
            "    steps:\n      - name: Run\n        run: |\n"
            "          # make unit\n          echo make\n          cmake .\n          remake\n",
            set(),
        ),
        (
            "    steps:\n      - run: python scripts/unit_test_shard.py --timings=scripts/unit_test_timings.json\n",
            {"scripts/unit_test_shard.py", "scripts/unit_test_timings.json"},
        ),
        (
            "    steps:\n      - run: |\n"
            "          # scripts/unit_test_shard.py scripts/unit_test_timings.json Makefile\n          pytest\n",
            set(),
        ),
    ],
    ids=[
        "inline-make",
        "multiline-make",
        "named-makefile",
        "step-name-only",
        "comment-echo-cmake-remake",
        "shard-and-timings",
        "commented-support-paths",
    ],
)
def test_support_files_detection(job_block: str, expected: set[str]) -> None:
    tracked = {"Makefile", "scripts/unit_test_shard.py", "scripts/unit_test_timings.json"}
    assert _support_files(job_block, tracked) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('pytest_plugins = "tests.plugin_helper"\n', {PLUGIN_HELPER}),
        ('pytest_plugins = ("tests.plugin_helper", "src.app")\n', {PLUGIN_HELPER, "pkg/src/app.py"}),
        ('pytest_plugins = ["tests.plugin_helper", dynamic_name]\n', {PLUGIN_HELPER}),
        ('pytest_plugins = {"tests.plugin_helper"}\n', {PLUGIN_HELPER}),
        ('pytest_plugins: tuple[str, ...] = ("tests.plugin_helper",)\n', {PLUGIN_HELPER}),
        ("pytest_plugins = get_plugins()\n", set()),
        ('import importlib\nimportlib.import_module("tests.dynamic_helper")\n', {DYNAMIC_HELPER}),
        ('from importlib import import_module\nimport_module("tests.dynamic_helper")\n', {DYNAMIC_HELPER}),
        ("import importlib\nimportlib.import_module(module_name)\n", set()),
    ],
    ids=[
        "str",
        "tuple",
        "list-mixed",
        "set",
        "annotated",
        "non-literal-plugins",
        "importlib-attr",
        "import-module-name",
        "non-literal-import",
    ],
)
def test_dynamic_test_modules_extraction(source: str, expected: set[str]) -> None:
    tree = parse_source(source)
    assert tree is not None
    index = build_module_index(BASE_FILES)
    assert _dynamic_test_modules(tree, PLAIN_TEST, index) == expected


@pytest.mark.parametrize(
    ("plain_source", "changed_path", "expected_untouched"),
    [
        ('pytest_plugins = ("tests.plugin_helper",)\n', PLUGIN_HELPER, False),
        ('pytest_plugins = ("tests.plugin_helper",)\n', PLUGIN_TRANSITIVE, False),
        ('pytest_plugins = ("src.app",)\n', "pkg/src/app.py", True),
        ('import importlib\nimportlib.import_module("tests.dynamic_helper")\n', DYNAMIC_HELPER, False),
        ('import importlib\nimportlib.import_module("src.app")\n', "pkg/src/app.py", True),
    ],
    ids=[
        "pytest-plugins-direct",
        "pytest-plugins-transitive",
        "pytest-plugins-non-test",
        "import-module-test",
        "import-module-non-test",
    ],
)
def test_dynamic_loaders_touch_named_job_only_for_tests_modules(
    tmp_path: Path, plain_source: str, changed_path: str, expected_untouched: bool
) -> None:
    ctx, head = _repo_with_change(
        tmp_path / "repo",
        {changed_path: f"{BASE_FILES[changed_path]}# changed\n"},
        base_overrides={PLAIN_TEST: plain_source},
    )
    jobs = _timed_jobs(ctx, head, [FailedRun(PLAIN_JOB, RUN_ID, "failure")], _GateReaders(_plain_github()))
    assert [job.untouched for job in jobs] == [expected_untouched]
