from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from scripts.check_json_files import main as check_json_files
from tests.test_ci_bookkeeping_wiring import GUARD, SKIP_ONLY, Step, split_steps

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "test-hygiene.yml"
PYPROJECT = REPO_ROOT / "pyproject.toml"
NATIVE_JSON_CHECK = "python3 scripts/check_json_files.py"
NATIVE_MARKDOWN_CHECK = 'python3 scripts/pinned_prettier.py --check "**/*.md"'
NATIVE_LINT_CHAIN = "uv run task check && uv run task lint-json && uv run task lint-yaml && uv run task lint-shell"
MODULE_BUDGET_LABEL = "contains(github.event.pull_request.labels.*.name, 'module-budget-change')"
ALLOWED_CONDITIONS = frozenset({"", GUARD, SKIP_ONLY, f"always() && {GUARD}"})
SKIPPED_DIRECTORY_NAMES = (".git", ".venv", "holon-coherence")


def workflow_steps() -> list[Step]:
    assert WORKFLOW.exists(), "the hygiene workflow moved"
    return split_steps(WORKFLOW.read_text(encoding="utf-8"), "hygiene")


def taskipy_tasks() -> dict[str, str]:
    assert PYPROJECT.exists(), "pyproject.toml moved"
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["taskipy"]["tasks"]


def write_tree(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_the_hygiene_workflow_invokes_no_make_target() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    runs = [line.strip()[len("run:") :].strip() for line in text.splitlines() if line.strip().startswith("run:")]

    assert runs
    assert [run for run in runs if re.search(r"\bmake\b", run)] == []
    assert NATIVE_JSON_CHECK in runs
    assert NATIVE_MARKDOWN_CHECK in runs
    assert NATIVE_LINT_CHAIN in runs


def test_pyproject_offers_the_native_lint_tasks_beside_the_unchanged_check() -> None:
    tasks = taskipy_tasks()

    assert {"lint-json", "lint-yaml", "lint-shell"} <= set(tasks)
    assert tasks["check"] == "task lint && task lint-docs"
    assert tasks["lint-docs"] == 'python scripts/pinned_prettier.py --check "**/*.md"'
    assert "scripts/check_json_files.py" in tasks["lint-json"]
    assert all(f'"{name}"' in tasks["lint-yaml"] for name in SKIPPED_DIRECTORY_NAMES)


def test_a_tree_of_valid_documents_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = write_tree(tmp_path, {"good.json": '{"a": 1}\n', "nested/good.jsonl": '{"a": 1}\n{"b": 2}\n'})

    assert check_json_files([str(root)]) == 0
    assert capsys.readouterr().err == ""


def test_a_malformed_json_file_is_named(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = write_tree(tmp_path, {"broken.json": '{"oops"\n'})

    assert check_json_files([str(root)]) == 1
    assert "broken.json" in capsys.readouterr().err


def test_a_malformed_jsonl_line_is_named_with_its_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = write_tree(tmp_path, {"rows.jsonl": '{"a": 1}\nnot json\n'})

    assert check_json_files([str(root)]) == 1
    error = capsys.readouterr().err
    assert "rows.jsonl" in error and "line 2" in error


def test_a_non_utf8_jsonl_file_is_reported_like_a_malformed_json_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "rows.jsonl").write_bytes(b'{"a": 1}\n\xff\xfe\n')

    assert check_json_files([str(tmp_path)]) == 1
    error = capsys.readouterr().err
    assert "rows.jsonl" in error and "invalid JSON at" in error and "Traceback" not in error


def test_the_pruned_directories_are_never_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = write_tree(
        tmp_path,
        {"good.json": '{"a": 1}\n', **{f"{name}/broken.json": "not json\n" for name in SKIPPED_DIRECTORY_NAMES}},
    )

    assert check_json_files([str(root)]) == 0
    assert capsys.readouterr().err == ""


def test_every_hygiene_step_keeps_the_bookkeeping_guard() -> None:
    steps = workflow_steps()
    conditions = {step.condition for step in steps}

    assert len(steps) >= 10
    assert conditions <= ALLOWED_CONDITIONS
    assert GUARD in conditions and SKIP_ONLY in conditions


def test_the_native_lint_step_still_exports_the_module_budget_label() -> None:
    native_lint = [step for step in workflow_steps() if NATIVE_LINT_CHAIN in step.text]

    assert len(native_lint) == 1
    assert MODULE_BUDGET_LABEL in native_lint[0].text
    assert "HOLON_ALLOW_MODULE_BUDGET_CHANGE" in native_lint[0].text
