from __future__ import annotations

import argparse
import io
import json

import pytest
from sandbox_executor import cli
from sandbox_executor.cli import doctor
from sandbox_executor.flow.github import token_scopes
from sandbox_executor.flow.github.token_scopes import REFRESH_COMMAND, TokenScopeReport

SENTINEL = "ghp_TESTSENTINEL"
WORKFLOW_WARNING = "WARNING: the GitHub token lacks the workflow scope"


def _fetcher(scopes: str | None):
    def fetch(url, headers, timeout):
        return 200, ({} if scopes is None else {"X-OAuth-Scopes": scopes})

    return fetch


def _report_environment(monkeypatch, fetch, token: str | None = SENTINEL) -> tuple[int, str]:
    if token is None:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    real_scope_report = token_scopes.scope_report
    monkeypatch.setattr(token_scopes, "scope_report", lambda: real_scope_report(fetch=fetch))
    out = io.StringIO()
    code = cli.report_budgets_and_envelope(out=out)
    return code, out.getvalue()


def test_a_classic_token_without_workflow_is_reported_and_warned(monkeypatch):
    code, output = _report_environment(monkeypatch, _fetcher("repo, read:org"))
    assert "github_token=classic source=GITHUB_TOKEN scopes=repo,read:org" in output
    assert WORKFLOW_WARNING in output and REFRESH_COMMAND in output
    assert code == 0 and SENTINEL not in output


def test_a_classic_token_with_workflow_has_no_warning(monkeypatch):
    code, output = _report_environment(monkeypatch, _fetcher("repo, workflow"))
    assert "scopes=repo,workflow" in output and "WARNING: the GitHub token" not in output
    assert code == 0 and SENTINEL not in output


def test_a_fine_grained_token_is_unverifiable_with_its_warning(monkeypatch):
    _, output = _report_environment(monkeypatch, _fetcher("repo"), token="github_pat_TESTSENTINEL")
    assert "github_token=fine-grained source=GITHUB_TOKEN scopes=unverifiable" in output
    assert "workflow scope cannot be verified" in output and "Workflows read/write" in output
    assert "github_pat_TESTSENTINEL" not in output


def test_no_token_is_reported_without_a_warning(monkeypatch):
    _, output = _report_environment(monkeypatch, _fetcher("repo"), token=None)
    assert "github_token=none (set GITHUB_TOKEN or run gh auth login)" in output
    assert "WARNING: the GitHub token" not in output


def test_the_default_report_never_reaches_the_api_and_leaks_nothing(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", SENTINEL)
    out = io.StringIO()
    assert cli.report_budgets_and_envelope(out=out) == 0
    assert "scopes=unverifiable" in out.getvalue() and SENTINEL not in out.getvalue()


def test_a_failing_report_is_isolated_and_value_free(monkeypatch):
    def broken():
        raise RuntimeError(f"boom {SENTINEL}")

    monkeypatch.setenv("GITHUB_TOKEN", SENTINEL)
    monkeypatch.setattr(token_scopes, "scope_report", broken)
    out = io.StringIO()
    assert cli.report_budgets_and_envelope(out=out) == 1
    assert "WARNING: doctor github token check failed unexpectedly (RuntimeError)" in out.getvalue()
    assert SENTINEL not in out.getvalue()


def test_json_doctor_lists_the_workflow_warning(monkeypatch, capsys):
    from sandbox_executor.preflight import PreflightResult, PreflightStatus

    monkeypatch.setenv("GITHUB_TOKEN", SENTINEL)
    monkeypatch.setattr(token_scopes, "scope_report", lambda: TokenScopeReport("oauth", "gh", ("repo",)))
    probe = PreflightResult(
        status=PreflightStatus.OK,
        agent="antigravity-agent",
        model="m",
        image="holon/agent-antigravity",
        exit_code=0,
        output_excerpt="",
        hint="",
    )
    args = argparse.Namespace(agent="antigravity-agent", model="gemini-3.8-flash-medium", json=True, timeout=None)
    monkeypatch.setattr(doctor, "run_preflight_probe", lambda *_args, **_kwargs: probe)
    cli.run_doctor(args, fetch=lambda url, timeout: b"{}")
    environment = json.loads(capsys.readouterr().out)["environment"]
    assert "github_token=oauth source=gh scopes=repo" in environment["lines"]
    assert any(line.startswith(WORKFLOW_WARNING) for line in environment["warnings"])


GRAPHQL_RESET = 1_800_000_600


@pytest.mark.parametrize(
    ("remaining", "line"),
    [(17, "github_graphql_remaining=17 reset=2027-01-15T08:10:00Z"), (None, "github_graphql_remaining=unknown")],
    ids=["known", "unknown"],
)
def test_the_graphql_remaining_figure_is_reported_without_changing_the_exit_code(monkeypatch, remaining, line):
    from sandbox_executor.cli import doctor_env
    from sandbox_executor.github_rate_limit_wait import GRAPHQL_RESOURCE, GitHubQuota

    quota = None if remaining is None else GitHubQuota(GRAPHQL_RESOURCE, remaining, GRAPHQL_RESET)
    monkeypatch.setattr(doctor_env, "read_quota", lambda *_args, **_kwargs: quota)

    code, output = _report_environment(monkeypatch, _fetcher("repo, workflow"))

    assert f"{line}\n" in output
    assert f"WARNING: {line}" not in output
    assert code == 0


def test_the_graphql_figure_comes_from_one_header_printing_graphql_call(monkeypatch):
    import subprocess

    from sandbox_executor import github_rate_limit_wait
    from sandbox_executor.cli import doctor_env

    calls: list[list[str]] = []
    headers = f"X-Ratelimit-Remaining: 4999\r\nX-Ratelimit-Reset: {GRAPHQL_RESET}\r\nX-Ratelimit-Resource: graphql\r\n"

    def header_printing_gh(argv, **_kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, headers, "")

    monkeypatch.setattr(doctor_env, "read_quota", github_rate_limit_wait.read_quota)
    monkeypatch.setattr(subprocess, "run", header_printing_gh)

    assert doctor_env._github_graphql_quota_line() == "github_graphql_remaining=4999 reset=2027-01-15T08:10:00Z"
    [argv] = calls
    assert argv[:4] == ["gh", "api", "--include", "graphql"]
    assert not [word for word in argv if "rate_limit" in word]
