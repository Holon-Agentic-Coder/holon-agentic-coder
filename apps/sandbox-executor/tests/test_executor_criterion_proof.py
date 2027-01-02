from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sandbox_executor.entrypoint.executor.criterion_proof as criterion_proof
import sandbox_executor.entrypoint.executor.criterion_proof_runs as proof_runs
import sandbox_executor.entrypoint.executor.outcome as outcome
import sandbox_executor.entrypoint.executor.seams as seams
from sandbox_executor.entrypoint.execution_args import ExecutionArgs
from sandbox_executor.entrypoint.executor.criterion_proof import (
    CRITERION_PROOF_CHECKED_FIELD,
    CRITERION_PROOF_PROVEN_FIELD,
    CRITERION_PROOF_RUNS_FIELD,
    CRITERION_PROOF_UNPROVEN_FIELD,
    run_criterion_proof,
)
from sandbox_executor.entrypoint.executor.criterion_proof_notes import (
    PROOF_SECTION_HEADING,
    criteria_needing_proof,
    is_valid_unchanged_quote,
    parse_proof_entries,
    validate_test_selector,
)
from sandbox_executor.entrypoint.executor.criterion_proof_runs import (
    BASE_STATUS_PASSED,
    BaseProofRun,
    BaseSelectorResult,
    HeadProofRun,
    HeadSelectorResult,
)
from sandbox_executor.entrypoint.executor.outcome import WorkChecker
from sandbox_executor.entrypoint.executor.prompt import ExecutionPromptInputs, build_execution_prompt
from sandbox_executor.entrypoint.executor.run import ExecutionRun

from tests.process_helpers import checked_git


def _git_repo(root: Path) -> Path:
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "test_demo.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    checked_git(root, "init", "-q", "-b", "main")
    checked_git(root, "add", "-A")
    checked_git(root, "commit", "-q", "-m", "init")
    checked_git(root, "checkout", "-q", "-b", "exec-branch")
    return root


def _make_run(repo: Path, criteria: list[str], notes_text: str = "") -> SimpleNamespace:
    notes_rel = "executions/E-1-test.md"
    notes_path = repo / notes_rel
    notes_path.parent.mkdir(parents=True, exist_ok=True)
    if notes_text:
        notes_path.write_text(notes_text, encoding="utf-8")
    intent = {"intent_id": "I-1", "target_branch": "main", "acceptance_criteria": criteria}
    return SimpleNamespace(
        repo_dir=str(repo),
        notes_rel=notes_rel,
        notes_path=str(notes_path),
        notes_report=None,
        notes_valid=True,
        exec_branch="exec-branch",
        plan_branch="plan-branch",
        plan_tip="HEAD",
        exec_status="success",
        failure_reason=None,
        summary="Plan executed successfully",
        intent_data=intent,
        args=SimpleNamespace(agent_name="codex", model_name="m"),
        _stage_timer=None,
        test_fields={},
    )


@pytest.mark.parametrize("with_template", [True, False], ids=["template", "built-in"])
def test_prompt_appends_proof_section_when_criteria_need_proof(tmp_path: Path, with_template: bool) -> None:
    if with_template:
        tpl = tmp_path / "holon-config" / "prompts" / "executor.template.md"
        tpl.parent.mkdir(parents=True)
        tpl.write_text("Run {plan_id} in {repo_dir}.\n\n{plan_content}\n", encoding="utf-8")
    intent = {"intent_id": "I-1", "acceptance_criteria": ["CLI prints the greeting"]}
    inputs = ExecutionPromptInputs({"plan_id": "P-1"}, "# Plan\n", intent)

    prompt = build_execution_prompt(str(tmp_path), "P-1", inputs, "E-1")

    assert PROOF_SECTION_HEADING in prompt
    assert "- CLI prints the greeting" in prompt
    assert "executions/E-1.md" in prompt


def test_prompt_without_acceptance_criteria_is_unchanged_and_adds_no_summary_fields(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    inputs_none = ExecutionPromptInputs({"plan_id": "P-1"}, "# Plan\n", {"intent_id": "I-1"})
    inputs_empty = ExecutionPromptInputs(
        {"plan_id": "P-1"}, "# Plan\n", {"intent_id": "I-1", "acceptance_criteria": []}
    )

    prompt_none = build_execution_prompt(str(repo), "P-1", inputs_none, "E-1")
    prompt_empty = build_execution_prompt(str(repo), "P-1", inputs_empty, "E-1")

    assert PROOF_SECTION_HEADING not in prompt_none
    assert PROOF_SECTION_HEADING not in prompt_empty
    run = _make_run(repo, [])
    assert run_criterion_proof(run) == {}


def test_exemptions_and_hybrid_ci_criterion(tmp_path: Path) -> None:
    criteria = [
        "uv run pytest passes in CI on the pull request",
        "Code is self-explaining: no docstrings and no comments except '# why:' comments "
        "that record a reason the code cannot show.",
        "No docstrings and no comments in added code",
        "uv run pytest passes in CI and the CLI prints the version",
        "Adds feature X with no docstrings and no comments",
    ]
    selected = criteria_needing_proof(str(tmp_path), {"acceptance_criteria": criteria})

    assert selected == (
        "uv run pytest passes in CI and the CLI prints the version",
        "Adds feature X with no docstrings and no comments",
    )


def test_split_part_only_requires_owned_criteria(tmp_path: Path) -> None:
    ledger = tmp_path / "holon-knowledge" / "ledger" / "plans.jsonl"
    ledger.parent.mkdir(parents=True)
    plan_row = {
        "plan_id": "P-1",
        "intent_branch": "I-1/_",
        "decomposition_decision": "decomposed",
        "sub_intents": [
            {"slug": "part-a", "description": "Part A", "goal": "Goal A", "delivers": ["Criterion A"]},
            {"slug": "part-b", "description": "Part B", "goal": "Goal B", "delivers": ["Criterion B"]},
        ],
    }
    ledger.write_text(json.dumps(plan_row) + "\n", encoding="utf-8")
    intent = {
        "slug": "part-a",
        "description": "Part A",
        "deciding_branch": "I-1/P-1/_",
        "acceptance_criteria": ["Criterion A", "Criterion B"],
    }

    assert criteria_needing_proof(str(tmp_path), intent) == ("Criterion A",)


def test_parse_proof_entries_handles_prettier_wrapping_bold_and_backticks() -> None:
    notes = (
        "# Execution Record\n\n"
        "## Acceptance Criteria Proof\n\n"
        "- **Criterion:** The CLI prints a greeting\n"
        "  when invoked with `--hello`.\n"
        "- **Tests:**\n"
        "  - `tests/test_cli.py::test_hello` (passed)\n"
        "  - `tests/test_cli.py::test_hello_flag`\n"
        "- **Entry point:** `holon hello` CLI\n"
        "- **Unchanged quote:** `keeps existing defaults`\n\n"
        "## Tests Run\n\n"
        "- `uv run pytest`\n"
    )

    entries = parse_proof_entries(notes)

    assert len(entries) == 1
    assert entries[0].criterion == "The CLI prints a greeting when invoked with `--hello`."
    assert entries[0].tests == ("tests/test_cli.py::test_hello", "tests/test_cli.py::test_hello_flag")
    assert entries[0].entry_point == "`holon hello` CLI"
    assert entries[0].unchanged_quote == "`keeps existing defaults`"


def test_parse_proof_entries_handles_backticked_field_labels_from_prompt() -> None:
    notes = (
        "## Acceptance Criteria Proof\n\n"
        "- `Criterion:` The CLI prints a greeting\n"
        "- `Tests:` `tests/test_cli.py::test_hello`\n"
        "- `Entry point:` `holon hello` CLI\n"
        "- `Unchanged quote:` `keeps existing defaults`\n"
    )

    entries = parse_proof_entries(notes)

    assert len(entries) == 1
    assert entries[0].criterion == "The CLI prints a greeting"
    assert entries[0].tests == ("tests/test_cli.py::test_hello",)
    assert entries[0].entry_point == "`holon hello` CLI"
    assert entries[0].unchanged_quote == "`keeps existing defaults`"


@pytest.mark.parametrize(
    ("criterion", "quote", "expected"),
    [
        ("The parser keeps existing behaviour as today.", "keeps existing behaviour", True),
        ("The output stays unchanged for older rows.", "stays unchanged", True),
        ("The API stays as today.", "as today", True),
        ("The parser adds a new flag.", "keeps existing behaviour", False),
        ("The parser adds a new flag.", "adds a new flag", False),
        ("The parser keeps existing behaviour.", "", False),
    ],
)
def test_unchanged_quote_validation(criterion: str, quote: str, expected: bool) -> None:
    assert is_valid_unchanged_quote(criterion, quote) is expected


@pytest.mark.parametrize(
    "bad_selector",
    [
        "",
        "tests/",
        "tests/test_demo.py",
        "tests/test_demo.py::",
        "-k",
        "--collect-only",
        "../outside/test_demo.py::test_ok",
        "/abs/test_demo.py::test_ok",
        "tests/untracked_file.py::test_ok",
        "src/app.py::test_ok",
    ],
)
def test_selector_allow_list_rejects_unsafe_or_incomplete_inputs(tmp_path: Path, bad_selector: str) -> None:
    repo = _git_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("X = 1\n", encoding="utf-8")
    known = frozenset({"tests/test_demo.py", "src/app.py"})

    assert validate_test_selector(bad_selector, str(repo), known) is not None


def test_selector_allow_list_accepts_tracked_test_and_starts_zero_runs_for_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _git_repo(tmp_path)
    notes = "## Acceptance Criteria Proof\n\n- Criterion: Adds greeting\n- Tests: tests/\n- Entry point: cli\n"
    run = _make_run(repo, ["Adds greeting"], notes)
    head_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        proof_runs,
        "run_head_proof_tests",
        lambda _repo, selectors, **_kw: head_calls.append(tuple(selectors)) or HeadProofRun({}),
    )
    monkeypatch.setattr(proof_runs, "run_base_proof_tests", lambda *_a, **_kw: BaseProofRun({}))
    monkeypatch.setattr(criterion_proof, "run_agent_turn", lambda *_a, **_kw: None)

    fields = run_criterion_proof(run)

    assert all(not call for call in head_calls)
    assert fields[CRITERION_PROOF_RUNS_FIELD] == 0
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD][0]["criterion"] == "Adds greeting"


@pytest.mark.parametrize(
    "notes",
    [
        "# Execution Record\n\nNo proof section.\n",
        "## Acceptance Criteria Proof\n\n- Criterion: Criterion one\n- Entry point: cli\n",
        "## Acceptance Criteria Proof\n\n- Criterion: Criterion one\n- Tests: tests/test_demo.py::test_ok\n",
        "## Acceptance Criteria Proof\n\n- Criterion: Stale wording before amend\n"
        "- Tests: tests/test_demo.py::test_ok\n- Entry point: cli\n",
    ],
    ids=["no-section", "no-test", "no-entry-point", "stale-wording"],
)
def test_missing_or_malformed_entries_trigger_one_repair_turn_and_report_unproven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notes: str
) -> None:
    repo = _git_repo(tmp_path)
    run = _make_run(repo, ["Criterion one"], notes)
    repair_prompts: list[str] = []
    monkeypatch.setattr(proof_runs, "run_head_proof_tests", lambda *_a, **_kw: HeadProofRun({}))
    monkeypatch.setattr(proof_runs, "run_base_proof_tests", lambda *_a, **_kw: BaseProofRun({}))
    monkeypatch.setattr(
        criterion_proof,
        "run_agent_turn",
        lambda _repo, _agent, _model, prompt: repair_prompts.append(prompt) or None,
    )

    fields = run_criterion_proof(run)

    assert len(repair_prompts) == 1
    assert "Criterion one" in repair_prompts[0]
    assert fields[CRITERION_PROOF_CHECKED_FIELD] == 1
    assert fields[CRITERION_PROOF_PROVEN_FIELD] == 0
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD][0]["criterion"] == "Criterion one"
    assert run.exec_status == "success"
    assert run.failure_reason is None


def test_repair_turn_failure_and_head_restoration_keep_status_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _git_repo(tmp_path)
    run = _make_run(repo, ["Criterion one"], "# Notes\n")
    monkeypatch.setattr(proof_runs, "run_head_proof_tests", lambda *_a, **_kw: HeadProofRun({}))
    monkeypatch.setattr(proof_runs, "run_base_proof_tests", lambda *_a, **_kw: BaseProofRun({}))

    def move_branch_and_fail(repo_dir: str, *_args: Any) -> Any:
        checked_git(Path(repo_dir), "checkout", "-q", "main")
        return SimpleNamespace(verdict="failed", reason="provider limit reached")

    monkeypatch.setattr(criterion_proof, "run_agent_turn", move_branch_and_fail)

    fields = run_criterion_proof(run)

    assert checked_git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "exec-branch"
    assert run.exec_status == "success"
    assert run.failure_reason is None
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD][0]["criterion"] == "Criterion one"
    assert "provider limit reached" in capsys.readouterr().err


def test_work_checker_order_and_skip_on_non_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path)
    order: list[str] = []
    monkeypatch.setattr(outcome, "finalise_execution_notes", lambda *_a: True)
    monkeypatch.setattr(WorkChecker, "_require_healthy_repo", lambda _self: None)
    monkeypatch.setattr(WorkChecker, "_guard_empty_diff", lambda _self: None)
    monkeypatch.setattr(WorkChecker, "_converge_markdown", lambda _self: None)
    monkeypatch.setattr(outcome, "run_self_check", lambda *_a, **_kw: order.append("self_check") or {})
    monkeypatch.setattr(outcome, "run_criterion_proof", lambda *_a, **_kw: order.append("criterion_proof") or {})
    monkeypatch.setattr(seams, "measure_run_tests", lambda *_a, **_kw: order.append("measure_run_tests") or {})

    run_ok = _make_run(repo, ["Criterion one"])
    WorkChecker(run_ok).check_work()
    assert order == ["self_check", "criterion_proof", "measure_run_tests"]

    order.clear()
    run_fail = _make_run(repo, ["Criterion one"])
    run_fail.exec_status = "failure"
    WorkChecker(run_fail).check_work()
    assert order == ["measure_run_tests"]


def test_unchanged_quote_skips_base_run_and_proves_criterion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path)
    criterion = "The executor keeps existing fields unchanged."
    notes = (
        "## Acceptance Criteria Proof\n\n"
        f"- Criterion: {criterion}\n"
        "- Tests: tests/test_demo.py::test_ok\n"
        "- Entry point: WorkChecker.check_work\n"
        "- Unchanged quote: keeps existing fields unchanged\n"
    )
    run = _make_run(repo, [criterion], notes)
    base_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        proof_runs,
        "run_head_proof_tests",
        lambda *_a, **_kw: HeadProofRun(
            {"tests/test_demo.py::test_ok": HeadSelectorResult("tests/test_demo.py::test_ok", True)}
        ),
    )
    monkeypatch.setattr(
        proof_runs,
        "run_base_proof_tests",
        lambda _r, _t, selectors, **_kw: (
            base_calls.append(tuple(selectors))
            or BaseProofRun({s: BaseSelectorResult(s, BASE_STATUS_PASSED) for s in selectors})
        ),
    )

    fields = run_criterion_proof(run)

    assert base_calls == [()]
    assert fields[CRITERION_PROOF_PROVEN_FIELD] == 1
    assert fields[CRITERION_PROOF_UNPROVEN_FIELD] == []


def test_codemod_skip_agent_never_runs_criterion_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []
    monkeypatch.setattr(outcome, "run_criterion_proof", lambda *_a, **_kw: called.append("proof") or {})
    args = ExecutionArgs.from_argv(["executor.py", "I-1/P-1/_", "codex", "m"])
    run = ExecutionRun(args)
    monkeypatch.setattr(run, "prepare_workspace", lambda: None)
    monkeypatch.setattr(run, "load_plan", lambda: None)
    monkeypatch.setattr(run.sub_intents, "record_decision", lambda: True)
    monkeypatch.setattr(run, "commit_steps", lambda: False)
    monkeypatch.setattr(run, "_exit_with_status", lambda _skip: None)

    run._run_steps()

    assert called == []
