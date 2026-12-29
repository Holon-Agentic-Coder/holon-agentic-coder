from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.entrypoint.test_failure_record import LEDGER_RELPATH, STAGE_5, recorded_failures
from sandbox_executor.failure_classification import UNDIAGNOSED_CLASSIFICATION
from sandbox_executor.flow.context import FlowContext, FlowStage, StageResult, StageStatus
from sandbox_executor.flow.github import ci_reverify
from sandbox_executor.flow.github.ci_failure_detail import short_sha
from sandbox_executor.flow.github.ci_reverify import _gh_failed_check_output, reverify_and_report
from sandbox_executor.flow.github.stage5_test_failure import check_log_failures
from sandbox_executor.flow.review import (
    consolidated_verification,
    loop_resolver_step,
    streaming_dispatch,
    streaming_drops,
    streaming_landing,
    streaming_patches,
)
from sandbox_executor.flow.review.consolidated_verification import _ConsolidatedTreeVerdict
from sandbox_executor.flow.review.loop_state import _ReviewLoopState
from sandbox_executor.flow.review.resolver import ResolverOutcome
from sandbox_executor.flow.review.streaming_landing import _ALREADY_FAILING_REASON
from sandbox_executor.ledger.merged import read_merged_rows

from tests.flow.review.test_streaming_buildup_and_collection import (
    _BULK_EDITS,
    _BULK_FILES,
    _assert_bulk_breakers_named_with_own_test,
    _assert_only_edits_landed,
    _init_real_repo,
    _record_buildup_entries,
    _run_e2e_streaming,
    _single_drop_by_finding,
)
from tests.flow.review.test_streaming_dropped_patches import (
    LOG_A,
    LOG_B,
    _check,
    _ci_inputs,
    _commit_file,
    _disp,
    _finding,
    _make_runtime,
    _status,
    _target,
)
from tests.flow.review.test_streaming_dropped_patches import _init_repo as _init_streaming_repo
from tests.process_helpers import checked_git

APPROVED = "a" * 40
FINAL = "b" * 40
BRANCH = "I-1-demo/P-2-CLA-CO5.5/E-3-CLA-CO5.5/_"
ALPHA = "tests/test_demo.py::test_alpha"
BETA = "tests/test_demo.py::test_beta"
RED_RECORD = {"state": "failed", "failed_checks": ["unit-tests"]}
GREEN_RECORD = {"state": "success"}
PYTEST_LINES = (
    "============================= FAILURES =============================",
    "____________________________ test_alpha ____________________________",
    "    def test_alpha():",
    ">       assert compute() == 3",
    "E       AssertionError: assert 2 == 3",
    "tests/test_demo.py:12: AssertionError",
    "____________________________ test_beta _____________________________",
    "    def test_beta():",
    ">       parse('x')",
    "E       ValueError: invalid literal for int() with base 10: 'x'",
    "tests/test_demo.py:20: ValueError",
    "=========================== short test summary info ============================",
    "FAILED tests/test_demo.py::test_alpha - AssertionError: assert 2 == 3",
    "FAILED tests/test_demo.py::test_beta - ValueError: invalid literal for int() with base 10: 'x'",
    "========================= 2 failed, 40 passed in 3.21s =========================",
)
LINT_LINES = (
    "Found 1 error.",
    "src/app.py:3:1: F401 `os` imported but unused",
    "Error: Process completed with exit code 1.",
)


def _gh_log(lines: tuple[str, ...], step: str = "Run tests") -> str:
    return "\n".join(f"unit-tests\t{step}\t2026-11-27T01:02:03.1234567Z {line}" for line in lines) + "\n"


CAPTURED_LOG = _gh_log(PYTEST_LINES)
LINT_LOG = _gh_log(LINT_LINES, step="Lint")


@pytest.fixture
def context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FlowContext:
    monkeypatch.setattr(ci_reverify, "invalidate_approval", lambda context, reverified: {"posted": False})
    monkeypatch.setattr(ci_reverify, "published_head_of", lambda repo_dir: FINAL)
    flow_context = FlowContext(
        target_worktree=str(tmp_path), execution_branch=BRANCH, token_reduce=False, agent="a", model="m"
    )
    flow_context.stage_results["review"] = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.HALTED_FOR_HUMAN,
        payload={"consensus": {"approved": True, "target_commit": APPROVED}},
    )
    return flow_context


def _test_failure_rows(tmp_path: Path) -> list[dict[str, Any]]:
    rows = read_merged_rows(os.path.join(tmp_path, *LEDGER_RELPATH))
    return [row for row in rows if row.get("action") == "test_failure"]


def test_failed_final_head_check_appends_one_stage_5_row_with_ids_excerpts_and_classification(
    context: FlowContext, tmp_path: Path
) -> None:
    reverified = reverify_and_report(context, str(tmp_path), RED_RECORD, True, failed_output=lambda r, h: CAPTURED_LOG)

    rows = _test_failure_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["stage"] == STAGE_5
    assert row["failing_test_ids"] == [ALPHA, BETA]
    assert set(row["test_excerpts"]) == {ALPHA, BETA}
    assert "E       AssertionError: assert 2 == 3" in row["test_excerpts"][ALPHA]
    assert "E       ValueError: invalid literal" in row["test_excerpts"][BETA]
    assert row["classification"] == UNDIAGNOSED_CLASSIFICATION
    assert row["action_origin"] == "calibration"
    assert re.fullmatch(r"[0-9a-f]{16}", row["failure_signature"])
    assert row["head_sha"] == FINAL
    assert row["run_id"] == f"E-3-CLA-CO5.5:{FINAL}"
    assert reverified["verdict"] == "red"
    assert reverified["test_failure_record"]["failure_signature"] == row["failure_signature"]


def test_green_final_head_check_appends_no_row_and_never_looks_up_the_log(context: FlowContext, tmp_path: Path) -> None:
    lookups: list[str] = []

    def lookup(repo_dir: str, head: str) -> str:
        lookups.append(head)
        return CAPTURED_LOG

    reverified = reverify_and_report(context, str(tmp_path), GREEN_RECORD, True, failed_output=lookup)

    assert lookups == []
    assert _test_failure_rows(tmp_path) == []
    assert "test_failure_record" not in reverified


@pytest.mark.parametrize("output", [LINT_LOG, ""])
def test_red_final_head_check_without_failing_tests_appends_no_row(
    context: FlowContext, tmp_path: Path, output: str
) -> None:
    reverified = reverify_and_report(context, str(tmp_path), RED_RECORD, True, failed_output=lambda r, h: output)

    assert _test_failure_rows(tmp_path) == []
    assert reverified["test_failure_record"] is None


def test_gh_lookup_runs_gh_in_the_repo_with_the_inherited_environment() -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def recorder(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        stdout = json.dumps([{"databaseId": 42}]) if argv[1:3] == ["run", "list"] else CAPTURED_LOG
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    output = _gh_failed_check_output("/repo", FINAL, run=recorder)

    assert output == CAPTURED_LOG
    assert [argv for argv, _ in calls] == [
        ["gh", "run", "list", "--commit", FINAL, "--status", "failure", "--json", "databaseId", "--limit", "3"],
        ["gh", "run", "view", "42", "--log-failed"],
    ]
    assert all(kwargs["cwd"] == "/repo" and "env" not in kwargs for _, kwargs in calls)


def test_gh_lookup_error_gives_empty_output() -> None:
    def failing(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("gh missing")

    assert _gh_failed_check_output("/repo", FINAL, run=failing) == ""


def test_log_prefix_is_stripped_before_parsing() -> None:
    ids, cleaned = check_log_failures(CAPTURED_LOG)

    assert cleaned.splitlines()[0] == PYTEST_LINES[0]
    assert ids == recorded_failures(cleaned)[0] == (ALPHA, BETA)
    assert check_log_failures("\n".join(PYTEST_LINES))[1] == "\n".join(PYTEST_LINES)


def test_log_content_tabs_survive_prefix_stripping() -> None:
    _, cleaned = check_log_failures("unit-tests\tRun tests\tE       assert 'a\tb' == 'ab'")
    assert cleaned == "E       assert 'a\tb' == 'ab'"


def test_branch_without_execution_segment_uses_one_unknown_id(context: FlowContext, tmp_path: Path) -> None:
    context.execution_branch = "I-1-demo/P-2-CLA-CO5.5/_"
    reverify_and_report(context, str(tmp_path), RED_RECORD, True, failed_output=lambda r, h: CAPTURED_LOG)

    [row] = _test_failure_rows(tmp_path)
    assert row["execution_id"] == "E-unknown"
    assert row["run_id"] == f"E-unknown:{FINAL}"


def test_stage5_row_is_committed_and_pushed_leaving_a_clean_tree(context: FlowContext, tmp_path: Path) -> None:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    checked_git(tmp_path, "init", "--bare", "-q", str(remote))
    checked_git(tmp_path, "init", "-q", "-b", BRANCH, str(repo))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        checked_git(repo, "config", key, value)
    checked_git(repo, "remote", "add", "origin", str(remote))
    checked_git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    checked_git(repo, "push", "-q", "origin", BRANCH)
    context.target_worktree = str(repo)

    reverified = reverify_and_report(context, str(repo), RED_RECORD, True, failed_output=lambda r, h: CAPTURED_LOG)

    assert reverified["test_failure_record"]["pushed"] is True
    assert checked_git(repo, "status", "--porcelain", strip=False) == ""
    assert checked_git(repo, "rev-parse", "HEAD", strip=False) == checked_git(remote, "rev-parse", BRANCH, strip=False)
    head_after_push = checked_git(repo, "rev-parse", "HEAD")
    assert reverified["test_failure_record"]["head_after_push"] == head_after_push
    assert f"ledger-only commit {short_sha(head_after_push)}" in reverified["report"]
    assert "test_failure" in checked_git(remote, "show", BRANCH, strip=False)


def test_nested_check_log_failures_match_flat_unit_job_ids_and_ignore_completed_process() -> None:
    node_id = "apps/sandbox-executor/tests/test_complexity_gate.py::test_function_complexity_and_nesting_ratchet"
    flat_log = (
        "unit\tRun unit tests\t2026-12-26T12:00:00.1234567Z "
        f"FAILED {node_id} - AssertionError: Functions exceeding complexity/nesting limits:\n"
    )
    nested_log = "\n".join(
        (
            "Workspace survival\tRun survival\t2026-12-26T12:00:01.1234567Z >       assert result.returncode == 0",
            "Workspace survival\tRun survival\t2026-12-26T12:00:01.1234567Z "
            f"E     FAILED {node_id} - AssertionError: Functions exceeding complexity/nesting limits:",
            "Workspace survival\tRun survival\t2026-12-26T12:00:01.1234567Z "
            "E    +  where 1 = CompletedProcess(args=['uv', 'run', 'pytest'], returncode=1, "
            "stdout='FAILED apps/sandbox-executor/tests/test_other.py::test_ignored\\n')",
        )
    )
    completed_process_only = (
        "Workspace survival\tRun survival\t2026-12-26T12:00:01.1234567Z "
        "E    +  where 1 = CompletedProcess(args=['uv', 'run', 'pytest'], returncode=1, "
        f"stdout='FAILED {node_id}\\n')\n"
    )

    flat_ids, _ = check_log_failures(flat_log)
    nested_ids, _ = check_log_failures(nested_log)
    ignored_ids, _ = check_log_failures(completed_process_only)

    assert flat_ids == (node_id,)
    assert nested_ids == flat_ids
    assert ignored_ids == ()


def _fail_lint_with(monkeypatch: pytest.MonkeyPatch, lint_errors: Callable[[Path], list[str]]) -> None:
    def lint_check(worktree: str) -> _ConsolidatedTreeVerdict | None:
        errors = lint_errors(Path(worktree))
        return _ConsolidatedTreeVerdict(False, False, "uv run task lint", "; ".join(errors)) if errors else None

    monkeypatch.setattr(consolidated_verification, "_failed_lint", lint_check)
    monkeypatch.setattr(streaming_landing, "_failed_lint", lint_check)


@pytest.mark.parametrize(
    ("named_paths", "importers_by_hub"),
    [
        (("notes/F1.md", "notes/F2.md", "notes/F3.md"), {}),
        (("good.py", "hub1.py", "lint_only.py"), {"hub1": 101}),
        (("hub1.py", "hub2.py", "lint_only.py"), {"hub1": 60, "hub2": 60}),
    ],
    ids=["no_finding_path_selects_a_test", "one_finding_path_over_the_cap", "only_joint_finding_paths_over_the_cap"],
)
def test_base_run_covers_the_tests_that_only_a_changed_path_of_a_patch_selects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    named_paths: tuple[str, ...],
    importers_by_hub: dict[str, int],
) -> None:
    files = {
        **{f"{hub}.py": "H = 1\n" for hub in importers_by_hub},
        **{
            f"tests/test_{hub}_{n}.py": f"import {hub}\n\ndef test_hub():\n    assert {hub}.H\n"
            for hub, count in importers_by_hub.items()
            for n in range(count)
        },
        "good.py": "G = 1\n",
        "state.txt": "bad\n",
        "tests/test_state.py": (
            "from pathlib import Path\nimport good\n\n"
            'def test_state():\n    assert good.G and Path("state.txt").read_text().strip() == "ok"\n'
        ),
    }
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
    _fail_lint_with(monkeypatch, lambda tree: ["lint error"] if (tree / "lint_only.py").exists() else [])
    edits = {"F1": ("good.py", "G = 2\n"), "F2": ("state.txt", "ok\n"), "F3": ("lint_only.py", "import os\n")}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, list(zip(edits, named_paths, strict=True)))

    assert outcome.pushed is True and outcome.error is None
    _assert_only_edits_landed(repo, edits, {"F1", "F2"})
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F3"} and drops["F3"].check == "uv run task lint"


def test_new_lint_error_after_a_kept_patch_repaired_lint_drops_only_its_own_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, {**_BULK_FILES, "style.py": "OLD = 1\n"})

    def lint_errors(tree: Path) -> list[str]:
        old = ["old lint error"] if "OLD" in (tree / "style.py").read_text(encoding="utf-8") else []
        return [*old, *(["new lint error"] if (tree / "lint_only.py").exists() else [])]

    _fail_lint_with(monkeypatch, lint_errors)
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {"F0": ("style.py", "CLEAN = 1\n"), **_BULK_EDITS, "F5": ("lint_only.py", "import os\n")}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    assert len(buildup_entries) == 1
    _assert_only_edits_landed(repo, edits, {"F0", "F3", "F4"})
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F1", "F2", "F5"}
    _assert_bulk_breakers_named_with_own_test(drops)
    assert drops["F5"].check == "uv run task lint" and drops["F5"].detail == "new lint error"


@pytest.mark.parametrize("case_count", [1, 20], ids=["after_the_search_for_causes", "after_a_cut_first_run"])
@pytest.mark.parametrize("last_red_repaired", [True, False], ids=["base_repaired", "one_base_failure_left"])
def test_patch_that_breaks_a_repaired_base_failure_again_drops_only_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case_count: int, last_red_repaired: bool
) -> None:
    files = {
        "red.txt": "bad\n",
        "guard.py": "G = 1\n",
        "other.py": "OK = False\n",
        "extra.py": "E = 1\n",
        "good.py": "V = 1\n",
        "tests/test_red.py": (
            "from pathlib import Path\nimport pytest\nimport extra\nimport good\nimport guard\nimport other\n\n"
            f'@pytest.mark.parametrize("i", range({case_count}))\n'
            "def test_red(i):\n"
            '    msg = f"red failure detail {i} " + ("R" * 160)\n'
            '    assert (Path("red.txt").read_text(), guard.G, extra.E) == ("ok\\n", 1, 1), msg\n\n'
            "def test_other():\n    assert other.OK and good.V\n"
        ),
    }
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {
        "F1": ("red.txt", "ok\n"),
        "F2": ("guard.py", "G = 2\n"),
        "F3": ("other.py", f"OK = {last_red_repaired}\nFIXED = 1\n"),
        "F4": ("extra.py", "E = 2\n"),
        "F5": ("good.py", "V = 2\n"),
    }

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    landed = {"F1", "F3", "F5"} if last_red_repaired else set()
    assert outcome.pushed is last_red_repaired and (outcome.error is None) is last_red_repaired
    assert [len(keys) for keys in buildup_entries] == [5]
    _assert_only_edits_landed(repo, edits, landed)
    drops = _single_drop_by_finding(coord)
    assert set(drops) == set(edits) - landed
    assert all("FAILED tests/test_red.py::test_red[" in drops[fid].detail for fid in ("F2", "F4"))
    assert all(drops[fid].detail == _ALREADY_FAILING_REASON for fid in set(drops) - {"F2", "F4"})


_UNIMPORTABLE_BASE_FILES = {
    "alpha.py": "A = 1\n",
    "beta.py": "B = 1\n",
    "good.py": "V = 1\n",
    "tests/test_unimportable.py": (
        "import absent_at_base\nimport alpha\nimport beta\nimport good\n\n"
        "if (alpha.A, beta.B) != (1, 1):\n"
        '    raise ImportError("alpha and beta must stay 1")\n\n'
        "def test_good():\n    assert good.V and absent_at_base\n"
    ),
}


def test_patches_beside_a_test_file_that_does_not_import_at_the_base_are_named_already_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, _UNIMPORTABLE_BASE_FILES)
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {"F1": ("alpha.py", "A = 1\nX = 1\n"), "F2": ("beta.py", "B = 1\nX = 1\n"), "F3": ("good.py", "V = 2\n")}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is False
    assert outcome.error is not None and "tests/test_unimportable.py" in outcome.error
    assert [len(keys) for keys in buildup_entries] == [3]
    _assert_only_edits_landed(repo, edits, set())
    drops = _single_drop_by_finding(coord)
    assert {fid: drop.detail for fid, drop in drops.items()} == dict.fromkeys(edits, _ALREADY_FAILING_REASON)


def test_patches_that_break_a_repaired_import_again_are_named_with_their_own_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, _UNIMPORTABLE_BASE_FILES)
    buildup_entries = _record_buildup_entries(monkeypatch)
    edits = {
        "F1": ("absent_at_base.py", "HERE = 1\n"),
        "F2": ("alpha.py", "A = 2\n"),
        "F3": ("good.py", "V = 2\n"),
        "F4": ("beta.py", "B = 2\n"),
    }

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    assert [len(keys) for keys in buildup_entries] == [4]
    _assert_only_edits_landed(repo, edits, {"F1", "F3"})
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F2", "F4"}
    assert all("alpha and beta must stay 1" in drop.detail for drop in drops.values())


def test_deliberately_skipped_push_is_not_reported_as_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base_sha = _init_streaming_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    unit = _check("Unit", "fail", "101")
    settled = _status(unit, _check("Lint", "pass", "102"))
    finding = _finding(id="FIND-SKIPPED", path="alpha.py")

    def resolver_fn(*, findings: list[Any], worktree: str, **_kwargs: Any) -> ResolverOutcome:
        if findings[0].id != finding.id:
            return ResolverOutcome(dispositions=(_disp(findings[0], "open"),), head_sha=base_sha)
        sha = _commit_file(worktree, "alpha.py", "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(finding, "applied", sha),), head_sha=sha)

    passing = _ConsolidatedTreeVerdict(True, True)
    monkeypatch.setattr(streaming_dispatch, "_consolidated_tree_verifier", lambda *_args: lambda _tree: passing)
    state = _ReviewLoopState.create(1, 1, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)
    state.last_ci_status = _status(unit, _check("Lint", "pending", "102"))
    ledger = tmp_path / "executions.jsonl"
    rt = _make_runtime(repo, ledger, _ci_inputs(lambda: settled), resolver_fn, state)
    rt.context.skip_push = True

    assert streaming_dispatch._run_streaming_pass(rt, state, [finding]) is True
    assert (repo / "alpha.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert checked_git(repo, "rev-parse", "origin/feature/drop") == base_sha
    answers = [(d.disposition, d.commit_sha) for d in state.all_dispositions if d.id == finding.id]
    assert answers == [("applied", None)]
    assert finding.id in {row.id for row in state.carried_rows}
    assert "push refused" not in "\n".join(rt.context.logs)
    assert streaming_drops._NO_CODE_KEY not in rt.context.review_state


def test_merge_conflict_on_a_non_ascii_name_is_reported_unquoted(tmp_path: Path) -> None:
    repo, _base = _init_streaming_repo(tmp_path, {"src/größe.py": "V = 1\n"})
    checked_git(repo, "checkout", "-q", "-b", "other")
    _commit_file(str(repo), "src/größe.py", "V = 2\n")
    checked_git(repo, "checkout", "-q", "feature/drop")
    _commit_file(str(repo), "src/größe.py", "V = 3\n")
    merge = subprocess.run(["git", "merge", "other"], cwd=repo, capture_output=True, text=True, check=False)

    assert merge.returncode != 0
    assert streaming_patches._conflict_paths(str(repo), "", "") == ("src/größe.py",)


def test_commit_of_a_ledger_file_with_a_non_ascii_name_keeps_the_same_code_head(tmp_path: Path) -> None:
    repo, base_sha = _init_streaming_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    context = FlowContext(target_worktree=str(repo))
    ledger_head = _commit_file(str(repo), "holon-knowledge/ledger/pending/größe.jsonl", "{}\n")

    assert streaming_drops._same_code_head(context, base_sha, ledger_head) is True
    code_head = _commit_file(str(repo), "größe.py", "VAL = 1\n")
    assert streaming_drops._same_code_head(context, base_sha, code_head) is False


def test_two_carried_ci_groups_have_numbered_ids_and_settle_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base_sha = _init_streaming_repo(tmp_path, {"alpha.py": "VAL = 1\n"})
    red = (_check("unit", "fail", "101"), _check("other-suite", "fail", "102"))

    def streamed(*, worktree: str, findings: list[Any], **_kwargs: Any) -> ResolverOutcome:
        sha = _commit_file(worktree, f"fix-{'one' if 'unit' in findings[0].summary else 'two'}.py", "VAL = 2\n")
        return ResolverOutcome(dispositions=(_disp(findings[0], "applied", sha),), head_sha=sha)

    refused = _ConsolidatedTreeVerdict(False, False, "uv run task lint", "lint fail")
    monkeypatch.setattr(streaming_dispatch, "_consolidated_tree_verifier", lambda *_args: lambda _tree: refused)
    state = _ReviewLoopState.create(1, 5, False, review_target="feature/drop")
    state.iteration = 1
    state.resolved_target = _target(head_sha=base_sha)
    state.last_ci_status = _status(*red, _check("Lint", "pending", "103"))
    settled = _status(*red, _check("Lint", "pass", "103"))
    ci_inputs = _ci_inputs(lambda: settled, logs={"unit": LOG_A, "other-suite": LOG_B})
    rt = _make_runtime(repo, tmp_path / "executions.jsonl", ci_inputs, streamed, state)
    assert streaming_dispatch._run_streaming_pass(rt, state, []) is True
    carried = {row.id: row for row in state.carried_rows}
    assert list(carried) == ["FIND-CI-001-RUN", "FIND-CI-001-2-RUN"]

    def one_of_two(**_kwargs: Any) -> dict[str, Any]:
        decided = {"FIND-CI-001-RUN": "applied", "FIND-CI-001-2-RUN": "open"}
        sha = _commit_file(str(repo), "alpha.py", "VAL = 2\n")
        return {"dispositions": [{"id": i, "disposition": d} for i, d in decided.items()], "head_sha": sha}

    rt.run_resolver_fn = one_of_two
    outcome = loop_resolver_step._dispatch_and_apply(rt, state, state.carried_rows)

    assert outcome is not None and outcome.pushed
    assert [d.id for d in state.all_dispositions if d.disposition == "applied"] == ["FIND-CI-001-RUN"]
    assert state.carried_rows == [carried["FIND-CI-001-2-RUN"]]


@pytest.mark.parametrize(
    ("order", "landed", "later"),
    [
        (("F1", "F2", "F3", "F4", "F5", "F6"), {"F3", "F4", "F5"}, "F6"),
        (("F6", "F5", "F1", "F2", "F3", "F4"), {"F3", "F4", "F6"}, "F5"),
    ],
    ids=["breakers_first", "joint_import_error_first"],
)
def test_two_breakers_and_a_joint_import_error_drop_only_their_own_patches_in_any_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, ...], landed: set[str], later: str
) -> None:
    files = {
        **_BULK_FILES,
        "tests/test_bulk.py": _BULK_FILES["tests/test_bulk.py"].replace("range(20)", "range(2)"),
        "five.py": "V = 1\n",
        "six.py": "V = 1\n",
        "tests/test_sum.py": (
            "import five\nimport six\n\n"
            "if five.V + six.V > 3:\n"
            '    raise ImportError("five and six do not fit together")\n\n'
            "def test_sum():\n    assert five.V + six.V <= 3\n"
        ),
    }
    repo, base_sha = _init_real_repo(tmp_path, monkeypatch, files)
    all_edits = {**_BULK_EDITS, "F5": ("five.py", "V = 2\n"), "F6": ("six.py", "V = 2\n")}
    edits = {fid: all_edits[fid] for fid in order}

    outcome, coord = _run_e2e_streaming(repo, base_sha, edits, [(fid, rel) for fid, (rel, _content) in edits.items()])

    assert outcome.pushed is True and outcome.error is None
    _assert_only_edits_landed(repo, edits, landed)
    drops = _single_drop_by_finding(coord)
    assert set(drops) == {"F1", "F2", later}
    _assert_bulk_breakers_named_with_own_test(drops)
    assert "tests/test_sum.py" in drops[later].detail
    assert "five and six do not fit together" in drops[later].detail
