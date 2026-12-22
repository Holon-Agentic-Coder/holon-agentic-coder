from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

from scripts import check_shallow_wrappers

TESTS_ROOT = Path(__file__).resolve().parent
MINIMUM_SCANNED_FILES = 800
MAXIMUM_SEAMS = 40

JUSTIFIED_SEAMS_BY_MODULE: dict[str, dict[str, str]] = {
    "cli/test_flow_runner_image.py": {
        "without_skip_preflight_env": "autouse fixture that undoes the HOLON_SKIP_PREFLIGHT the root conftest sets",
    },
    "conftest.py": {
        "real_coherence_install_probe": "five call sites in four modules request it by name and need it after the stub",
    },
    "executor_fixtures.py": {
        "_agent_turns_use_run_cmd": "autouse fixture that ten modules opt into by importing its name",
    },
    "flow/conftest.py": {
        "_flow_repos_template": "session-scoped fixture that several modules request by name",
    },
    "flow/review/test_consolidated_tree_verification.py": {
        "no_ambient_pytest_addopts": "autouse fixture that isolates the tests from the runner's pytest options",
    },
    "flow/review/test_fixed_run_failures.py": {
        "context": "fixture that about 25 tests request by name",
    },
    "flow/review/test_resolver_touch_set.py": {
        "passing_verify": "patch fixture that five tests select with usefixtures",
    },
    "flow/review/test_skip_redundant_review_tests.py": {
        "no_failure_loop": "autouse fixture that stubs the host failure loop",
    },
    "flow/stages/conftest.py": {
        "no_origin_reconcile": "used through usefixtures, and test_fixture_discovery_subset.py checks that it is found",
    },
    "flow/stages/test_execute_steps.py": {
        "ctx": "fixture that 34 tests request by name",
    },
    "flow/test_admission.py": {
        "own_plan": "fixture that 37 tests request by name",
    },
    "flow/test_review_local_tests.py": {
        "no_failure_loop": "autouse fixture that stubs the host failure loop",
    },
    "flow/test_review_pre_existing_gate.py": {
        "real_review_workspace_head": "autouse fixture that restores the function after the root conftest stubs it",
    },
    "test_ci_merge_push_gate.py": {
        "_empty_checkout": "autouse fixture that runs each test in an empty directory",
    },
}


def unexpected_and_stale(
    wrappers_by_module: Mapping[str, Iterable[str]], seams_by_module: Mapping[str, Iterable[str]]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    found, justified = (
        Counter((module, name) for module, names in by_module.items() for name in names)
        for by_module in (wrappers_by_module, seams_by_module)
    )
    return sorted((found - justified).elements()), sorted((justified - found).elements())


@pytest.fixture(scope="module")
def wrappers_by_module() -> dict[str, list[str]]:
    return {
        path.relative_to(TESTS_ROOT).as_posix(): [
            finding.name for finding in check_shallow_wrappers.scan_file(path, TESTS_ROOT)[1]
        ]
        for path in sorted(TESTS_ROOT.rglob("*.py"))
    }


def test_scan_covers_the_whole_test_tree(wrappers_by_module: dict[str, list[str]]) -> None:
    assert len(wrappers_by_module) > MINIMUM_SCANNED_FILES


def test_wrappers_in_the_tree_are_exactly_the_justified_seams(wrappers_by_module: dict[str, list[str]]) -> None:
    unexpected, stale = unexpected_and_stale(wrappers_by_module, JUSTIFIED_SEAMS_BY_MODULE)
    assert unexpected == []
    assert stale == []


def test_the_tree_holds_at_most_the_allowed_number_of_seams(wrappers_by_module: dict[str, list[str]]) -> None:
    assert sum(map(len, wrappers_by_module.values())) <= MAXIMUM_SEAMS


def test_a_reintroduced_git_wrapper_is_unexpected(tmp_path: Path) -> None:
    module = tmp_path / "test_reintroduced.py"
    module.write_text(
        "def _git(cwd, *args):\n    return subprocess.run(['git', *args], cwd=cwd).stdout.strip()\n",
        encoding="utf-8",
    )
    _, findings = check_shallow_wrappers.scan_file(module, tmp_path)
    found = {module.name: [finding.name for finding in findings]}
    assert unexpected_and_stale(found, {}) == ([(module.name, "_git")], [])


def test_a_second_wrapper_with_a_justified_name_is_unexpected() -> None:
    seams = {"test_module.py": ["context"]}
    found = {"test_module.py": ["context", "context"]}
    assert unexpected_and_stale(found, seams) == ([("test_module.py", "context")], [])


def test_a_seam_without_a_matching_wrapper_is_stale() -> None:
    assert unexpected_and_stale({"test_module.py": []}, {"test_module.py": ["context"]}) == (
        [],
        [("test_module.py", "context")],
    )
