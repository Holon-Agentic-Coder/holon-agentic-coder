from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review import main_baseline_guard
from sandbox_executor.flow.review.approval_gates import DiffGate, record_diff_gate
from sandbox_executor.flow.review.ci_failure_routing import (
    BLOCK,
    DEFECT,
    MAIN_BASELINE,
    RESOLVE,
    FailedRun,
    _last_routing,
    record_routing,
)
from sandbox_executor.flow.review.main_baseline_guard import (
    MAX_BASELINE_LOG_READS,
    BaselineSeams,
    BaselineVerdict,
    baseline_sync_refusal,
    gh_failing_paths_reader,
    inherited_failure,
    inspect_main_baseline,
    is_guarded_check,
    parse_failing_paths,
    record_baseline_block,
)
from sandbox_executor.flow.target_probe import TargetProbe
from sandbox_executor.ledger import read_merged_rows

HEAD = "a" * 40
TARGET = "b" * 40
BROKEN = "pkg/tests/test_sample.py"
UNFORMATTED = "pkg/bad_format.py"
OVERSIZED = "pkg/big_module.py"
OWN = "pkg/own_change.py"
TRACKED = frozenset({BROKEN, UNFORMATTED, OVERSIZED, OWN})
PYTEST_OUTPUT = (
    "rootdir: /home/runner/work/repo/repo/pkg/own_change.py",
    "FAILED pkg/tests/test_sample.py::test_broken - assert 1 == 2",
    "1 failed, 3 passed in 0.12s",
)
STEP_FAILED = "##[error]Process completed with exit code 1."


def _step_log(*output: str, command: str = "uv run task test", closing: str = STEP_FAILED) -> str:
    header = (f"##[group]Run {command}", "shell: /usr/bin/bash -e {0}", "##[endgroup]")
    lines = [*header, *output, closing]
    return "".join(f"unit\tRun tests\t2026-12-01T00:00:{n:02d}.0000000Z {line}\n" for n, line in enumerate(lines))


PYTEST_LOG = _step_log(*PYTEST_OUTPUT)
REAL_JOB_PREFIX = "hygiene (ubuntu-latest)\tUNKNOWN STEP\t"
REAL_AGENT_DEFAULTS = "apps/sandbox-executor/src/sandbox_executor/agent_defaults.py"
REAL_UNFORMATTED = "executions/E-1795801956-ANA-G4N.md"
REAL_TRACKED = frozenset(
    {
        "Makefile",
        REAL_UNFORMATTED,
        REAL_AGENT_DEFAULTS,
        "scripts/check_module_budgets.py",
        "scripts/check_self_explaining.py",
        "holon-config/hygiene/module_budgets.json",
    }
)
REAL_WHOLE_JOB_LINES = (
    "\ufeff2026-11-27T20:59:59.0497145Z Current runner version: '2.338.2'",
    '2026-11-27T21:00:13.1274679Z ##[group]Run if [ "$MODULE_BUDGET_CHANGE_LABEL" = "true" ]; then '
    "export HOLON_ALLOW_MODULE_BUDGET_CHANGE=1; fi",
    "2026-11-27T21:00:13.1275952Z \x1b[36;1muv run python scripts/check_module_budgets.py\x1b[0m",
    "2026-11-27T21:00:13.1310000Z ##[endgroup]",
    f"2026-11-27T21:00:13.2334246Z ##[notice]module budget: lower the override of {REAL_AGENT_DEFAULTS} "
    "from 494 to 481",
    "2026-11-27T21:00:13.2366805Z Module budgets passed: 426 modules (default 350, 24 overrides, 0 excluded)",
    "2026-11-27T21:00:13.3561637Z holon-config/hygiene/module_budgets.json is unchanged; "
    "no label authorisation is needed.",
    "2026-11-27T21:00:13.3685895Z ##[group]Run uv run python scripts/check_self_explaining.py",
    "2026-11-27T21:00:13.3720286Z ##[endgroup]",
    "2026-11-27T21:00:13.8089952Z Self-explaining check passed (9 changed file(s)).",
    "2026-11-27T21:00:17.6304372Z ##[group]Run make lint",
    "2026-11-27T21:00:17.6304866Z \x1b[36;1mmake lint\x1b[0m",
    "2026-11-27T21:00:17.6341270Z shell: /usr/bin/bash -e {0}",
    "2026-11-27T21:00:17.6343340Z ##[endgroup]",
    "2026-11-27T21:00:17.6476873Z Validating JSON and JSONL files with jq...",
    "2026-11-27T21:00:21.9748314Z Checking formatting...",
    f"2026-11-27T21:00:29.3725840Z [\x1b[33mwarn\x1b[39m] {REAL_UNFORMATTED}",
    "2026-11-27T21:00:58.0147809Z [\x1b[33mwarn\x1b[39m] Code style issues found in the above file. "
    "Run Prettier with --write to fix.",
    "2026-11-27T21:00:58.0649186Z \u274c Markdown formatting check failed",
    "2026-11-27T21:00:58.0651755Z make: *** [Makefile:477: lint-md] Error 1",
    "2026-11-27T21:00:58.0658370Z ##[error]Process completed with exit code 2.",
    "2026-11-27T21:00:58.0759268Z ##[group]Run ./.github/actions/ci-timing-gate",
    "2026-11-27T21:00:58.0935630Z ##[endgroup]",
    "2026-11-27T21:00:58.1371866Z CI runtime budget check passed: 50.1s <= 300.0s",
    "2026-11-27T21:00:58.1559705Z Post job cleanup.",
    "2026-11-27T21:00:58.2443794Z [command]/usr/bin/git version",
)
REAL_WHOLE_JOB_LOG = "".join(f"{REAL_JOB_PREFIX}{line}\n" for line in REAL_WHOLE_JOB_LINES)
PROXY_URL = "http://proxy.invalid:3128"
GH_STUB = """#!/bin/sh
here="$(dirname "$0")"
printf '%s\\n' "$HTTPS_PROXY" "$DOCKER_CLI_HINTS" "$*" > "$here/seen"
cat "$here/failed.log"
"""


def _ctx(tmp_path: Path, **kwargs: Any) -> FlowContext:
    (tmp_path / "holon-knowledge" / "ledger").mkdir(parents=True, exist_ok=True)
    return FlowContext(
        repo_dir=str(tmp_path),
        execution_branch="I-1-x/P-1-A/E-1-A/_",
        agent="a",
        model="m",
        token_reduce=False,
        **kwargs,
    )


def _approved_ctx(tmp_path: Path, **kwargs: Any) -> FlowContext:
    ctx = _ctx(tmp_path, **kwargs)
    record_diff_gate(ctx, DiffGate(True, HEAD, None, "main"))
    return ctx


def _check(name: str = "unit", run_id: str | None = "21", conclusion: str = "failure") -> dict[str, Any]:
    status = "completed" if conclusion else "in_progress"
    return {"name": name, "status": status, "conclusion": conclusion, "run_id": run_id}


FAILED_UNIT_RUN = FailedRun("unit", "31", "failure")


def _seams(
    checks: list[dict[str, Any]] | None,
    paths: dict[str, tuple[str, ...]],
    changed: tuple[str, ...] | None = (OWN,),
    target: str | None = TARGET,
) -> BaselineSeams:
    return BaselineSeams(
        target_head=lambda: target,
        probe=lambda _sha: checks,
        failing_paths=lambda run_id: paths.get(str(run_id)),
        changed_paths=lambda _target, _head: changed,
    )


def _never_read(*_args: Any) -> Any:
    raise AssertionError("the guard read a seam before a cheaper check could refuse")


NEVER_READ = BaselineSeams(
    target_head=_never_read, probe=_never_read, failing_paths=_never_read, changed_paths=_never_read
)
RED_UNIT = [_check(), _check("hygiene", "22", "success")]
INHERITED = {"21": (BROKEN,), "31": (BROKEN,)}
VERDICT = BaselineVerdict(TARGET, ("unit",), (BROKEN,))
MOVED_TARGET = TargetProbe("origin/main", TARGET, HEAD, "c" * 40, True)


def _fragment(tmp_path: Path) -> Path:
    return tmp_path / "holon-knowledge" / "ledger" / "pending" / "executions" / "_unscoped.jsonl"


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    res = subprocess.run(["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo_with_red_target(tmp_path: Path, pr_files: dict[str, str]) -> tuple[FlowContext, str, str]:
    _git(tmp_path, "init", "-q", "-b", "main")
    target = _commit(tmp_path, {BROKEN: "def test_broken():\n    assert 1 == 2\n", OWN: "A = 1\n"}, "target")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", target)
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    head = _commit(tmp_path, pr_files, "own change")
    return _ctx(tmp_path), target, head


def _gh_log(logs: dict[str, str], calls: list[list[str]]) -> Any:
    def run_gh(argv: list[str], _repo_dir: str, _proxy_env: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, logs[argv[3]], "")

    return run_gh


@pytest.mark.parametrize(
    ("name", "guarded"),
    [("hygiene", True), ("unit", True), ("unit (3.12)", True), ("unit-slow", False), ("e2e", False), ("", False)],
)
def test_only_hygiene_and_unit_checks_are_guarded(name: str, guarded: bool) -> None:
    assert is_guarded_check(name) is guarded


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("\n".join(PYTEST_OUTPUT), (BROKEN,)),
        ("ERROR pkg/tests/test_sample.py - ImportError: cannot import name 'gone'", (BROKEN,)),
        ("F401 [*] `os` imported but unused\n --> pkg/tests/test_sample.py:1:8\n", (BROKEN,)),
        ("pkg/tests/test_sample.py:1:8: F401 [*] `os` imported but unused", (BROKEN,)),
        ("Would reformat: pkg/bad_format.py\n1 file would be reformatted", (UNFORMATTED,)),
        ("::error::module budget: pkg/big_module.py: 400 lines exceeds its limit of 350; split it", (OVERSIZED,)),
        ("pkg/own_change.py:12: added docstring (code is self-explaining)", (OWN,)),
        ("/home/runner/work/repo/repo/pkg/tests/test_sample.py:7: AssertionError", (BROKEN,)),
        (
            "Would reformat: pkg/own_change.py\nWould reformat: pkg/bad_format.py\npkg/own_change.py:1:1:",
            (UNFORMATTED, OWN),
        ),
        ("error: The lockfile at `uv.lock` needs to be updated, but `--check` was provided.", ()),
        ("FAILED other/tests/test_untracked.py::test_gone - assert False", ()),
        ("Process completed with exit code 1.", ()),
        ("", ()),
    ],
    ids=[
        "pytest-summary-wins-over-other-tokens",
        "pytest-collection-error",
        "ruff-full",
        "ruff-concise",
        "ruff-format",
        "module-budget",
        "self-explaining",
        "runner-absolute-path-suffix",
        "sorted-without-duplicates",
        "lockfile-names-no-tracked-path",
        "untracked-path",
        "no-path",
        "empty",
    ],
)
def test_failing_paths_are_read_from_a_failed_step_log(output: str, expected: tuple[str, ...]) -> None:
    assert parse_failing_paths(_step_log(*output.splitlines()), TRACKED) == expected


def test_a_whole_job_log_names_only_the_paths_its_failed_step_printed() -> None:
    assert parse_failing_paths(REAL_WHOLE_JOB_LOG, REAL_TRACKED) == (REAL_UNFORMATTED,)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("make: *** [Makefile:477: lint-md] Error 1", ()),
        ("make[1]: *** [Makefile:12: lint] Error 2\nmake: *** [Makefile:477: lint-md] Error 2", ()),
        ("Makefile:12: *** missing separator.  Stop.", ("Makefile",)),
    ],
    ids=["make", "recursive-make", "a-broken-makefile-is-still-named"],
)
def test_the_error_line_of_make_itself_names_no_failing_path(output: str, expected: tuple[str, ...]) -> None:
    log = _step_log(*output.splitlines(), command="make lint", closing="##[error]Process completed with exit code 2.")
    assert parse_failing_paths(log, REAL_TRACKED) == expected


def test_a_path_printed_by_a_passing_step_or_after_the_failed_one_is_not_a_failing_path() -> None:
    passing = _step_log(f"Would reformat: {UNFORMATTED}", closing="1 file checked")
    cleanup = f"unit\tPost Run tests\t2026-12-01T00:01:00.0000000Z Cache saved for {OVERSIZED}\n"
    assert parse_failing_paths(passing + PYTEST_LOG + passing + cleanup, TRACKED) == (BROKEN,)


@pytest.mark.parametrize(
    "log",
    [
        "\n".join(PYTEST_OUTPUT),
        _step_log(*PYTEST_OUTPUT, closing="1 failed"),
        _step_log("no tests ran", command=f"uv run pytest {BROKEN}"),
        f"unit\tRun {BROKEN}\t2026-12-01T00:00:00.0000000Z ##[error]Process completed with exit code 1.\n",
    ],
    ids=["no-step-marker", "no-step-failed", "path-only-in-the-echoed-command", "path-only-in-the-step-name"],
)
def test_a_log_without_a_failed_step_that_printed_a_path_names_nothing(log: str) -> None:
    assert parse_failing_paths(log, TRACKED) == ()


def test_a_red_guarded_check_outside_the_pr_diff_is_a_baseline_verdict() -> None:
    verdict = inspect_main_baseline("unused", TARGET, (OWN,), _seams(RED_UNIT, INHERITED))
    assert verdict == VERDICT
    assert verdict is not None and verdict.reason() == (
        f"origin/main {TARGET[:7]} is red on unit at {BROKEN}, which this PR does not touch (main-baseline-failing)"
    )
    assert verdict.as_record() == {
        "target_ref": "origin/main",
        "target_sha": TARGET,
        "failing_checks": ["unit"],
        "failing_paths": [BROKEN],
        "reason": verdict.reason(),
    }


def test_the_reason_names_at_most_three_paths() -> None:
    verdict = BaselineVerdict(TARGET, ("hygiene", "unit"), ("a.py", "b.py", "c.py", "d.py", "e.py"))
    assert "is red on hygiene, unit at a.py, b.py, c.py and 2 more, which" in verdict.reason()


@pytest.mark.parametrize(
    ("checks", "paths", "pr_paths"),
    [
        ([_check(conclusion="success"), _check("hygiene", "22", "success")], INHERITED, (OWN,)),
        ([_check(), _check("hygiene", "22", "")], INHERITED, (OWN,)),
        ([_check("e2e"), _check(conclusion="success")], INHERITED, (OWN,)),
        (RED_UNIT, {}, (OWN,)),
        (RED_UNIT, {"21": ()}, (OWN,)),
        ([_check(run_id=None)], INHERITED, (OWN,)),
        (
            [_check(f"unit ({n})", str(n)) for n in range(MAX_BASELINE_LOG_READS + 1)],
            {str(n): (BROKEN,) for n in range(MAX_BASELINE_LOG_READS + 1)},
            (OWN,),
        ),
        (RED_UNIT, INHERITED, (OWN, BROKEN)),
        (None, INHERITED, (OWN,)),
        ([], INHERITED, (OWN,)),
    ],
    ids=[
        "green-baseline",
        "pending-guarded-check",
        "only-an-unguarded-check-failed",
        "unreadable-log",
        "log-names-no-path",
        "no-run-id",
        "more-failures-than-the-read-cap",
        "failing-path-inside-the-pr-diff",
        "checks-unknown",
        "no-checks",
    ],
)
def test_an_unknown_or_green_baseline_gives_no_verdict(
    checks: list[dict[str, Any]] | None, paths: dict[str, tuple[str, ...]], pr_paths: tuple[str, ...]
) -> None:
    assert inspect_main_baseline("unused", TARGET, pr_paths, _seams(checks, paths)) is None


def test_one_log_is_read_per_run_however_many_jobs_failed_in_it() -> None:
    read: list[str | None] = []

    def failing_paths(run_id: str | None) -> tuple[str, ...]:
        read.append(run_id)
        return (BROKEN,)

    checks = [_check(f"unit ({n})", "21") for n in range(MAX_BASELINE_LOG_READS + 1)]
    seams = BaselineSeams(probe=lambda _sha: checks, failing_paths=failing_paths)
    verdict = inspect_main_baseline("unused", TARGET, (OWN,), seams)
    assert verdict is not None and len(verdict.failing_checks) == MAX_BASELINE_LOG_READS + 1
    assert read == ["21"]


def test_a_red_baseline_refuses_the_sync_into_an_approved_head(tmp_path: Path) -> None:
    ctx, probe = _approved_ctx(tmp_path), MOVED_TARGET
    refusal = baseline_sync_refusal(ctx, probe, _seams(RED_UNIT, INHERITED))
    assert refusal is not None
    assert (refusal.status, refusal.head_before, refusal.head_after) == ("deferred", HEAD, HEAD)
    assert (refusal.target_sha, refusal.probe, refusal.error) == (TARGET, probe, VERDICT.reason())
    assert ctx.review_state["main_baseline"] == {**VERDICT.as_record(), "head_sha": HEAD}
    assert any("refused" in line and MAIN_BASELINE in line for line in ctx.logs)


def test_a_green_baseline_refuses_nothing(tmp_path: Path) -> None:
    ctx = _approved_ctx(tmp_path)
    green = [_check(conclusion="success"), _check("hygiene", "22", "success")]
    assert baseline_sync_refusal(ctx, MOVED_TARGET, _seams(green, INHERITED)) is None
    assert "main_baseline" not in ctx.review_state


def test_an_unreadable_pr_diff_refuses_nothing_and_reads_no_check(tmp_path: Path) -> None:
    seams = BaselineSeams(probe=_never_read, failing_paths=_never_read, changed_paths=lambda _target, _head: None)
    assert baseline_sync_refusal(_approved_ctx(tmp_path), MOVED_TARGET, seams) is None


def test_no_approval_no_moved_target_and_a_dry_run_are_decided_before_any_read(tmp_path: Path) -> None:
    assert baseline_sync_refusal(_ctx(tmp_path), MOVED_TARGET, NEVER_READ) is None
    assert baseline_sync_refusal(_approved_ctx(tmp_path), replace(MOVED_TARGET, moved=False), NEVER_READ) is None
    assert baseline_sync_refusal(_approved_ctx(tmp_path, dry_run=True), MOVED_TARGET, NEVER_READ) is None


def test_a_failure_the_target_already_has_is_inherited(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    assert inherited_failure(ctx, HEAD, [FAILED_UNIT_RUN], _seams(RED_UNIT, INHERITED)) == VERDICT
    assert "main_baseline" not in ctx.review_state


def test_the_verdict_names_the_target_branch_of_the_intent(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, intent_data={"target_branch": "release"})
    verdict = inherited_failure(ctx, HEAD, [FAILED_UNIT_RUN], _seams(RED_UNIT, INHERITED))
    assert verdict is not None and verdict.reason().startswith(f"origin/release {TARGET[:7]} is red on unit")


@pytest.mark.parametrize(
    ("runs", "seams"),
    [
        ([FailedRun("hygiene", "31", "failure")], _seams(RED_UNIT, INHERITED)),
        ([FAILED_UNIT_RUN], _seams(RED_UNIT, {"21": (BROKEN,), "31": (BROKEN, OVERSIZED)})),
        ([FAILED_UNIT_RUN], _seams(RED_UNIT, {"21": (BROKEN,)})),
        ([FAILED_UNIT_RUN], _seams(RED_UNIT, INHERITED, changed=(OWN, BROKEN))),
        ([FAILED_UNIT_RUN], _seams([_check(conclusion="success")], INHERITED)),
        ([FAILED_UNIT_RUN], _seams(RED_UNIT, INHERITED, changed=None)),
    ],
    ids=[
        "check-is-green-on-the-target",
        "head-fails-at-a-path-the-target-does-not",
        "head-log-unreadable",
        "pr-diff-touches-a-failing-path",
        "green-baseline",
        "pr-diff-unknown",
    ],
)
def test_a_failure_the_pr_may_own_is_not_inherited(tmp_path: Path, runs: list[FailedRun], seams: BaselineSeams) -> None:
    assert inherited_failure(_ctx(tmp_path), HEAD, runs, seams) is None


@pytest.mark.parametrize(
    ("head", "runs"),
    [
        (HEAD, []),
        (None, [FAILED_UNIT_RUN]),
        (HEAD, [FailedRun("e2e", "31", "failure")]),
        (HEAD, [FAILED_UNIT_RUN, FailedRun("lint", "32", "failure")]),
        (HEAD, [replace(FAILED_UNIT_RUN, run_id=None)]),
    ],
    ids=["no-run", "no-head", "unguarded-check", "one-unguarded-check-among-guarded", "no-run-id"],
)
def test_an_unguarded_or_unidentified_failure_is_decided_before_any_read(
    tmp_path: Path, head: str | None, runs: list[FailedRun]
) -> None:
    assert inherited_failure(_ctx(tmp_path), head, runs, NEVER_READ) is None


def test_an_unknown_target_head_is_decided_before_the_diff_and_the_checks(tmp_path: Path) -> None:
    seams = BaselineSeams(
        target_head=lambda: None, probe=_never_read, failing_paths=_never_read, changed_paths=_never_read
    )
    assert inherited_failure(_ctx(tmp_path), HEAD, [FAILED_UNIT_RUN], seams) is None


def test_a_block_is_one_appended_routing_row_and_a_blocked_on_record(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    record_routing(ctx, HEAD, DEFECT, RESOLVE, [FAILED_UNIT_RUN])
    before = _fragment(tmp_path).read_bytes()
    blocked_on = record_baseline_block(ctx, HEAD, [FAILED_UNIT_RUN], VERDICT)
    after = _fragment(tmp_path).read_bytes()
    assert after.startswith(before) and len(after[len(before) :].decode().splitlines()) == 1
    row = read_merged_rows(str(tmp_path / "holon-knowledge" / "ledger" / "executions.jsonl"))[-1]
    assert row["action_id"].startswith("ACT-CIROUTE")
    assert row["labels"] == ["review", "ci-failure-routing", MAIN_BASELINE]
    routing = row["ci_failure_routing"]
    assert (routing["classification"], routing["decision"], routing["run_ids"]) == (MAIN_BASELINE, BLOCK, ["31"])
    last = _last_routing(ctx)
    assert last is not None and (last["decision"], last["action_id"]) == (BLOCK, row["action_id"])
    record = {**VERDICT.as_record(), "head_sha": HEAD}
    assert blocked_on == {"head_sha": HEAD, "finding_ids": [], "reason": MAIN_BASELINE, "main_baseline": record}
    assert ctx.review_state["main_baseline"] == record
    assert any("the resolver is not dispatched" in line for line in ctx.logs)


def test_outside_a_git_checkout_the_default_readers_know_nothing_and_never_run_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_baseline_guard, "_run_gh", _never_read)
    monkeypatch.setattr(main_baseline_guard, "probe_head_checks", _never_read)
    assert inherited_failure(_ctx(tmp_path), HEAD, [FAILED_UNIT_RUN]) is None
    assert baseline_sync_refusal(_approved_ctx(tmp_path), MOVED_TARGET) is None
    missing = FlowContext(repo_dir=str(tmp_path / "missing"), token_reduce=False)
    assert inherited_failure(missing, HEAD, [FAILED_UNIT_RUN]) is None


def test_the_default_readers_take_the_target_head_the_pr_diff_and_the_tracked_paths_from_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, target, head = _repo_with_red_target(tmp_path, {OWN: "A = 2\n"})
    calls: list[list[str]] = []
    monkeypatch.setattr(main_baseline_guard, "_run_gh", _gh_log({"21": PYTEST_LOG, "31": PYTEST_LOG}, calls))
    seams = BaselineSeams(probe=lambda sha: RED_UNIT if sha == target else None)
    assert inherited_failure(ctx, head, [FAILED_UNIT_RUN], seams) == BaselineVerdict(target, ("unit",), (BROKEN,))
    assert calls == [["gh", "run", "view", run_id, "--log-failed"] for run_id in ("21", "31")]


def test_a_failing_test_the_pr_added_is_seen_in_the_head_log_and_is_not_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    added = "pkg/tests/test_added.py"
    ctx, target, head = _repo_with_red_target(tmp_path, {added: "def test_added():\n    assert False\n"})
    head_log = _step_log(*PYTEST_OUTPUT, f"FAILED {added}::test_added - assert False")
    monkeypatch.setattr(main_baseline_guard, "_run_gh", _gh_log({"21": PYTEST_LOG, "31": head_log}, []))
    seams = BaselineSeams(probe=lambda sha: RED_UNIT if sha == target else None)
    assert inherited_failure(ctx, head, [FAILED_UNIT_RUN], seams) is None


def test_a_pr_that_touches_the_failing_path_owns_the_failure_and_its_own_log_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, target, head = _repo_with_red_target(tmp_path, {BROKEN: "def test_broken():\n    assert 2 == 3\n"})
    calls: list[list[str]] = []
    monkeypatch.setattr(main_baseline_guard, "_run_gh", _gh_log({"21": PYTEST_LOG, "31": PYTEST_LOG}, calls))
    seams = BaselineSeams(probe=lambda sha: RED_UNIT if sha == target else None)
    assert inherited_failure(ctx, head, [FAILED_UNIT_RUN], seams) is None
    assert calls == [["gh", "run", "view", "21", "--log-failed"]]


def test_a_pr_that_renames_the_failing_path_owns_the_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, target, own_change = _repo_with_red_target(tmp_path, {OWN: "A = 2\n"})
    _git(tmp_path, "mv", BROKEN, "pkg/tests/test_renamed.py")
    head = _commit(tmp_path, {}, "rename the failing test")
    renamed = _git(tmp_path, "diff", "--name-status", "-M", f"{own_change}...{head}")
    assert renamed.split() == ["R100", BROKEN, "pkg/tests/test_renamed.py"]
    monkeypatch.setattr(main_baseline_guard, "_run_gh", _gh_log({"21": PYTEST_LOG, "31": PYTEST_LOG}, []))
    seams = BaselineSeams(probe=lambda sha: RED_UNIT if sha == target else None)
    assert inherited_failure(ctx, head, [FAILED_UNIT_RUN], seams) is None


@pytest.mark.parametrize(
    "failure",
    [
        OSError("gh is not installed"),
        subprocess.TimeoutExpired(["gh"], 30),
        subprocess.CompletedProcess(["gh"], 1, "", "run 21 not found"),
    ],
    ids=["gh-missing", "gh-timeout", "gh-refused"],
)
def test_an_unreadable_log_is_unknown_not_empty(monkeypatch: pytest.MonkeyPatch, failure: Any) -> None:
    def run_gh(*_args: Any) -> Any:
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(main_baseline_guard, "_run_gh", run_gh)
    reader = gh_failing_paths_reader("unused", {}, TRACKED)
    assert reader("21") is None
    assert reader(None) is None


def test_gh_failing_paths_reader_runs_gh_under_the_proxy_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    (stub_dir / "gh").write_text(GH_STUB, encoding="utf-8")
    (stub_dir / "gh").chmod(0o755)
    (stub_dir / "failed.log").write_text(PYTEST_LOG, encoding="utf-8")
    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)

    reader = gh_failing_paths_reader(str(tmp_path), {"HTTPS_PROXY": PROXY_URL}, TRACKED)

    assert reader("77") == (BROKEN,)
    assert (stub_dir / "seen").read_text(encoding="utf-8").splitlines() == [
        PROXY_URL,
        "false",
        "run view 77 --log-failed",
    ]
