from __future__ import annotations

import ast
import logging
import subprocess
import sys
from pathlib import Path
from urllib.error import URLError

import pytest
from sandbox_executor import github_token
from sandbox_executor.flow.github.token_scopes import (
    LOGIN_COMMAND,
    REFRESH_COMMAND,
    USER_API_URL,
    CommandRunner,
    TokenScopeReport,
    resolve_github_token,
    scope_report,
    touches_workflows,
    workflow_scope_error,
)

SENTINEL = "ghp_TESTSENTINEL"
FINE_GRAINED = "github_pat_TESTSENTINEL"
WORKFLOW_PATHS = [".github/workflows/ci.yml"]


class FakeFetcher:
    def __init__(self, headers=None, status=200, error=None):
        self.headers = headers or {}
        self.status = status
        self.error = error
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, dict(headers), timeout))
        if self.error is not None:
            raise self.error
        return self.status, self.headers


def _report(token=SENTINEL, **fetcher_kwargs):
    fetcher = FakeFetcher(**fetcher_kwargs)
    return scope_report(environ={"GITHUB_TOKEN": token}, fetch=fetcher), fetcher


def test_a_token_without_the_workflow_scope_fails_a_workflow_touch_set_with_the_refresh_command():
    report, fetcher = _report(headers={"X-OAuth-Scopes": "repo, read:org"})
    assert report.scopes == ("repo", "read:org")
    error = workflow_scope_error(report, touches_workflows(WORKFLOW_PATHS))
    assert error is not None and REFRESH_COMMAND in error and ".github/workflows/ci.yml" in error
    assert fetcher.calls[0][0] == USER_API_URL
    assert fetcher.calls[0][1]["Authorization"] == f"Bearer {SENTINEL}"


def test_the_same_token_passes_a_touch_set_without_workflow_files():
    report, _ = _report(headers={"X-OAuth-Scopes": "repo, read:org"})
    assert workflow_scope_error(report, touches_workflows(["apps/x.py"])) is None


def test_a_token_with_the_workflow_scope_passes_a_workflow_touch_set():
    report, _ = _report(headers={"x-oauth-scopes": "repo, workflow"})
    assert report.has_workflow
    assert workflow_scope_error(report, touches_workflows(WORKFLOW_PATHS)) is None


def test_a_fine_grained_token_is_unverifiable_and_makes_no_request():
    report, fetcher = _report(token=FINE_GRAINED, headers={"X-OAuth-Scopes": "repo"})
    assert fetcher.calls == []
    assert report.token_type == "fine-grained" and not report.verifiable
    assert workflow_scope_error(report, WORKFLOW_PATHS) is None
    assert "scopes=unverifiable" in report.format_line()


def test_a_classic_token_without_a_scopes_header_is_unverifiable():
    report, _ = _report(headers={"Content-Type": "application/json"})
    assert not report.verifiable and "X-OAuth-Scopes" in report.detail
    assert workflow_scope_error(report, WORKFLOW_PATHS) is None


def test_an_empty_scopes_header_is_a_classic_token_with_no_scopes():
    report, _ = _report(headers={"X-OAuth-Scopes": ""})
    assert report.scopes == ()
    assert "scopes=none" in report.format_line()
    assert workflow_scope_error(report, WORKFLOW_PATHS) is not None


@pytest.mark.parametrize(
    "error", [URLError(f"no route for {SENTINEL}"), OSError("network blocked")], ids=["url-error", "os-error"]
)
def test_a_failed_request_is_unverifiable_and_its_reason_carries_no_token(error):
    report, _ = _report(error=error)
    assert not report.verifiable and "failed" in report.detail
    assert SENTINEL not in report.detail


def test_a_non_ok_status_is_unverifiable():
    report, _ = _report(status=401, headers={"X-OAuth-Scopes": "repo"})
    assert not report.verifiable and "401" in report.detail


def test_no_token_against_workflow_paths_names_the_login_command():
    report = scope_report(environ={}, run=lambda argv: subprocess.CompletedProcess(argv, 1, "", "not logged in"))
    assert report.token_type == "none"
    error = workflow_scope_error(report, WORKFLOW_PATHS)
    assert error is not None and LOGIN_COMMAND in error
    assert workflow_scope_error(report, []) is None


@pytest.mark.parametrize(
    ("entry", "touches"),
    [
        (".github/workflows/ci.yml", True),
        ("./.github/workflows/release.yaml", True),
        (".github/workflows/", True),
        (".github/**", True),
        (".github/workflows/*.yml", True),
        ("**", True),
        (".github/", True),
        (".github/CODEOWNERS", False),
        ("apps/**", False),
        ("docs/workflows/x.md", False),
    ],
)
def test_touches_workflows_truth_table(entry, touches):
    assert (touches_workflows([entry]) != []) is touches


def test_touches_workflows_dedupes_and_names_only_the_workflow_entries():
    paths = [".github/workflows/ci.yml", "apps/x.py", ".github/workflows/ci.yml", ".github/**"]
    assert touches_workflows(paths) == [".github/workflows/ci.yml", ".github/**"]


@pytest.mark.parametrize(
    ("token", "label"),
    [
        ("ghp_x", "classic"),
        ("gho_x", "oauth"),
        ("github_pat_x", "fine-grained"),
        ("ghs_x", "app"),
        ("ghu_x", "user-to-server"),
        ("xyz", "unknown"),
    ],
)
def test_token_type_comes_from_the_prefix(token, label):
    assert _report(token=token, headers={"X-OAuth-Scopes": "repo"})[0].token_type == label


def test_the_token_value_never_appears_in_reports_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    report, _ = _report(headers={"X-OAuth-Scopes": "repo"})
    error = workflow_scope_error(report, WORKFLOW_PATHS) or ""
    for text in (report.format_line(), repr(report), str(report), error, report.detail, caplog.text):
        assert SENTINEL not in text


def test_resolve_github_token_prefers_github_token_then_gh_token_then_gh():
    calls = []

    def gh(argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "gho_FROMGH\n", "")

    assert resolve_github_token({"GITHUB_TOKEN": "a", "GH_TOKEN": "b"}, gh) == ("a", "GITHUB_TOKEN")
    assert resolve_github_token({"GH_TOKEN": "b"}, gh) == ("b", "GH_TOKEN")
    assert calls == []
    assert resolve_github_token({}, gh) == ("gho_FROMGH", "gh")
    assert calls == [["gh", "auth", "token"]]


def test_resolve_github_token_survives_a_failing_gh():
    def broken(argv):
        raise OSError("gh vanished")

    assert resolve_github_token({}, broken) == (None, "none")


def test_the_scope_report_checks_the_token_the_sandbox_is_handed(monkeypatch):
    from sandbox_executor.launcher import container_env, mounts

    monkeypatch.undo()
    monkeypatch.setenv("GH_TOKEN", SENTINEL)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    assert resolve_github_token is mounts.resolve_github_token
    assert resolve_github_token is github_token.resolve_github_token
    assert CommandRunner is mounts.CommandRunner
    assert resolve_github_token() == (SENTINEL, "GH_TOKEN")
    assert container_env.forwarded_env("planner", "antigravity", pin_workspace=False)["GITHUB_TOKEN"] == SENTINEL


def test_report_format_line_names_type_source_and_scopes():
    line = TokenScopeReport("classic", "gh", ("repo", "workflow")).format_line()
    assert line == "github_token=classic source=gh scopes=repo,workflow"


def test_a_user_to_server_token_is_unverifiable_without_a_request():
    report, fetcher = _report(token="ghu_TESTSENTINEL", headers={"X-OAuth-Scopes": ""})
    assert not report.verifiable and fetcher.calls == []
    assert workflow_scope_error(report, WORKFLOW_PATHS) is None


def test_an_empty_scopes_header_from_an_unknown_token_is_unverifiable():
    report, _ = _report(token="xyz_TESTSENTINEL", headers={"X-OAuth-Scopes": ""})
    assert not report.verifiable and "empty scopes header" in report.detail
    assert workflow_scope_error(report, WORKFLOW_PATHS) is None


def test_an_empty_scopes_header_from_a_classic_token_means_no_scopes():
    report, _ = _report(headers={"X-OAuth-Scopes": ""})
    assert report.scopes == ()
    assert REFRESH_COMMAND in (workflow_scope_error(report, WORKFLOW_PATHS) or "")


_SRC_ROOT = Path(__file__).resolve().parents[3] / "src"
_FLOW_GITHUB_DIR = _SRC_ROOT / "sandbox_executor" / "flow" / "github"
_GITHUB_TOKEN_FILE = _SRC_ROOT / "sandbox_executor" / "github_token.py"
_FLOW_GITHUB_PACKAGE = ("sandbox_executor", "flow", "github")


def _resolve_import_from(node: ast.ImportFrom, package_parts: tuple[str, ...]) -> list[str]:
    if node.level > 0:
        drop = node.level - 1
        base = package_parts[: len(package_parts) - drop] if drop < len(package_parts) else ()
        parts = (*base, *([node.module] if node.module else ()))
    else:
        parts = (node.module,) if node.module else ()
    prefix = ".".join(parts)
    targets = [prefix] if prefix else []
    targets.extend(f"{prefix}.{alias.name}" if prefix else alias.name for alias in node.names if alias.name != "*")
    return targets


def _imported_targets(source: str, package_parts: tuple[str, ...]) -> list[str]:
    targets: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            targets.extend(_resolve_import_from(node, package_parts))
    return targets


def _launcher_imports(source: str, package_parts: tuple[str, ...]) -> list[str]:
    return [
        target
        for target in _imported_targets(source, package_parts)
        if target == "sandbox_executor.launcher" or target.startswith("sandbox_executor.launcher.")
    ]


@pytest.mark.parametrize(
    "snippet",
    [
        "import sandbox_executor.launcher.mounts",
        "from sandbox_executor.launcher.mounts import resolve_github_token",
        "from sandbox_executor import launcher",
        "from ... import launcher",
        "from ...launcher import mounts",
        "from ...launcher.mounts import resolve_github_token",
        "def load():\n    from sandbox_executor.launcher.mounts import resolve_github_token\n",
        "def load():\n    from ...launcher.mounts import resolve_github_token\n",
    ],
)
def test_launcher_import_detector_catches_absolute_relative_and_deferred_imports(snippet):
    assert _launcher_imports(snippet, _FLOW_GITHUB_PACKAGE)


def test_flow_github_package_has_zero_launcher_imports():
    py_files = sorted(_FLOW_GITHUB_DIR.rglob("*.py"))
    assert py_files
    violations: list[str] = []
    for py_file in py_files:
        package_parts = py_file.relative_to(_SRC_ROOT).parent.parts
        found = _launcher_imports(py_file.read_text(encoding="utf-8"), package_parts)
        if found:
            violations.append(f"{py_file.relative_to(_SRC_ROOT)}: {found}")
    assert violations == []


_GITHUB_TOKEN_LEAF_IMPORTS = {
    "sandbox_executor.github_rate_limit_wait": _GITHUB_TOKEN_FILE.with_name("github_rate_limit_wait.py"),
    "sandbox_executor.github_rate_limit_scope": _GITHUB_TOKEN_FILE.with_name("github_rate_limit_scope.py"),
}
_GITHUB_TOKEN_LEAF_PREFIXES = tuple(f"{leaf}." for leaf in _GITHUB_TOKEN_LEAF_IMPORTS)


def _non_stdlib_imports(source_file: Path) -> list[str]:
    allowed = sys.stdlib_module_names | {"__future__"}
    targets = _imported_targets(source_file.read_text(encoding="utf-8"), ("sandbox_executor",))
    return sorted({target for target in targets if target.split(".")[0] not in allowed})


def _non_leaf_imports(source_file: Path) -> list[str]:
    return [
        target
        for target in _non_stdlib_imports(source_file)
        if target not in _GITHUB_TOKEN_LEAF_IMPORTS and not target.startswith(_GITHUB_TOKEN_LEAF_PREFIXES)
    ]


def test_github_token_is_acyclic_stdlib_leaf_module():
    assert _non_leaf_imports(_GITHUB_TOKEN_FILE) == []
    for leaf_file in _GITHUB_TOKEN_LEAF_IMPORTS.values():
        assert _non_leaf_imports(leaf_file) == []
    assert _non_stdlib_imports(_GITHUB_TOKEN_LEAF_IMPORTS["sandbox_executor.github_rate_limit_scope"]) == []
