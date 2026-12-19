import ast
from pathlib import Path

import pytest

PACKAGE_DIR = Path(__file__).resolve().parents[1] / "src" / "sandbox_executor"
RESOLVER_MODULE = "env_resolve.py"

MIGRATED_MODULES = (
    "local_llm.py",
    "runners/pi.py",
    "attribution_check.py",
    "entrypoint/git_locks.py",
    "entrypoint/agent_output_block.py",
    "entrypoint/test_measurement.py",
    "entrypoint/execution_workspace.py",
    "launcher/proxy_image.py",
)

DIRECT_ENV_READ_ALLOWLIST: dict[str, int] = {
    "agent_runner.py": 2,
    "agent_runner_base.py": 2,
    "calibration/generate.py": 1,
    "cli/commands/review.py": 2,
    "config_env_report.py": 1,
    "e2e_harness.py": 2,
    "entrypoint/executor/agent_output.py": 4,
    "entrypoint/executor/commands.py": 4,
    "entrypoint/executor/pre_push.py": 1,
    "entrypoint/executor_test_run.py": 1,
    "entrypoint/resolver_test_failure.py": 1,
    "flow/stages/plan_support.py": 5,
    "launcher/coherence.py": 6,
    "launcher/proxy_attach.py": 1,
    "launcher/sidecar.py": 1,
    "launcher/sidecar_plan.py": 5,
    "module_budget_guard.py": 2,
    "preflight.py": 2,
    "preflight_cooldown.py": 1,
    "preflight_result.py": 1,
    "redaction.py": 1,
    "runners/antigravity.py": 2,
    "runners/codex.py": 1,
    "runners/spec.py": 1,
}
DIRECT_ENV_READ_CEILING = 63


def is_os_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def is_direct_env_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    called = node.func
    calls_getenv = called.attr == "getenv" and isinstance(called.value, ast.Name) and called.value.id == "os"
    calls_environ_get = called.attr == "get" and is_os_environ(called.value)
    return calls_getenv or calls_environ_get


def is_direct_env_read(node: ast.AST) -> bool:
    subscripts_environ = isinstance(node, ast.Subscript) and is_os_environ(node.value)
    return subscripts_environ or is_direct_env_call(node)


def count_direct_env_reads(source: str) -> int:
    tree = ast.parse(source)
    return sum(1 for node in ast.walk(tree) if is_direct_env_read(node))


def direct_env_reads_by_file(package_dir: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in sorted(package_dir.rglob("*.py")):
        relative = path.relative_to(package_dir).as_posix()
        reads = count_direct_env_reads(path.read_text(encoding="utf-8"))
        if relative != RESOLVER_MODULE and reads:
            counts[relative] = reads
    return counts


def allowance_violations(counts: dict[str, int], allowlist: dict[str, int]) -> list[str]:
    violations = []
    for relative, reads in sorted(counts.items()):
        allowance = allowlist.get(relative, 0)
        if reads > allowance:
            violations.append(
                f"{relative} has {reads} direct environment reads, allowance {allowance}: "
                "route new reads through sandbox_executor.env_resolve"
            )
    return violations


def lowerable_entries(counts: dict[str, int], allowlist: dict[str, int]) -> list[str]:
    hints = []
    for relative, allowance in sorted(allowlist.items()):
        reads = counts.get(relative, 0)
        if reads < allowance:
            hints.append(f"lower DIRECT_ENV_READ_ALLOWLIST[{relative!r}] from {allowance} to {reads}")
    return hints


def test_no_file_exceeds_its_direct_env_read_allowance() -> None:
    counts = direct_env_reads_by_file(PACKAGE_DIR)

    assert allowance_violations(counts, DIRECT_ENV_READ_ALLOWLIST) == []


def test_allowlist_total_stays_within_ceiling() -> None:
    assert sum(DIRECT_ENV_READ_ALLOWLIST.values()) <= DIRECT_ENV_READ_CEILING


def test_allowlist_entries_name_existing_files_with_positive_counts() -> None:
    for relative, allowance in DIRECT_ENV_READ_ALLOWLIST.items():
        assert (PACKAGE_DIR / relative).is_file(), relative
        assert allowance > 0, relative


def test_migrated_modules_and_resolver_are_not_allowlisted() -> None:
    counts = direct_env_reads_by_file(PACKAGE_DIR)

    for relative in (*MIGRATED_MODULES, RESOLVER_MODULE):
        assert relative not in DIRECT_ENV_READ_ALLOWLIST
        assert relative not in counts


def test_reports_allowlist_entries_that_can_be_lowered(capsys: pytest.CaptureFixture[str]) -> None:
    counts = direct_env_reads_by_file(PACKAGE_DIR)

    with capsys.disabled():
        for hint in lowerable_entries(counts, DIRECT_ENV_READ_ALLOWLIST):
            print(hint)


def test_audit_rule_counts_calls_and_subscripts_in_any_context() -> None:
    source = "\n".join(
        (
            "import os",
            "a = os.getenv('X')",
            "b = os.environ.get('X', '')",
            "c = os.environ['X']",
            "os.environ['X'] = 'value'",
        )
    )

    assert count_direct_env_reads(source) == 4


def test_audit_rule_ignores_mappings_and_environ_passed_as_value() -> None:
    source = "\n".join(
        (
            "import os",
            "a = env.get('X')",
            "b = run(env=os.environ)",
            "c = os.environ.copy()",
            "d = env['X']",
        )
    )

    assert count_direct_env_reads(source) == 0


def test_count_below_allowance_passes_with_a_hint() -> None:
    counts = {"module.py": 1}
    allowlist = {"module.py": 3}

    assert allowance_violations(counts, allowlist) == []
    assert lowerable_entries(counts, allowlist) == ["lower DIRECT_ENV_READ_ALLOWLIST['module.py'] from 3 to 1"]


def test_count_over_allowance_or_unlisted_file_fails() -> None:
    counts = {"module.py": 4, "unlisted.py": 1}
    allowlist = {"module.py": 3}

    violations = allowance_violations(counts, allowlist)

    assert len(violations) == 2
    assert violations[0].startswith("module.py has 4")
    assert violations[1].startswith("unlisted.py has 1")
