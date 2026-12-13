import os
import subprocess
from pathlib import Path

import pytest
from sandbox_executor.attribution_check import (
    ATTRIBUTION_PREFIXES,
    ROBOT_EMOJI,
    STRICT_ENV,
    attribution_allows_publish,
    attribution_is_strict,
    check_attribution,
    find_attribution_trailers,
    is_attribution_line,
)

from scripts.check_commit_trailers import ATTRIBUTION_PREFIXES as CI_PREFIXES
from scripts.check_commit_trailers import ROBOT_EMOJI as CI_ROBOT_EMOJI
from scripts.check_commit_trailers import find_attribution_lines

TRAILER = "Co-authored-by: Holon Executor Agent <executor@holon.local>"

ROBOT_FOOTER = "\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)"

PARITY_CORPUS = (
    "Co-authored-by: Someone <someone@example.com>",
    "co-authored-by: someone <someone@example.com>",
    "CO-AUTHORED-BY: someone <someone@example.com>",
    "co-developed-by: someone <someone@example.com>",
    "Generated-By: tool",
    "ASSISTED-BY: someone <someone@example.com>",
    "Generated with [Claude Code](https://claude.com/claude-code)",
    ROBOT_FOOTER,
    " \U0001f916 Co-authored-by: Holon Executor Agent <executor@holon.local>",
    "feat: a normal subject line",
    "This line mentions co-authored-by but does not start with it.",
    "\U0001f916",
    "co-authorship is fine",
)


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=True)
    return res.stdout


def _runner(repo: Path):
    return lambda args: _git(repo, *args)


def _commit(repo: Path, name: str, message: str) -> None:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


def test_prefixes_and_robot_emoji_match_commit_trailer_script() -> None:
    assert ATTRIBUTION_PREFIXES == CI_PREFIXES
    assert ROBOT_EMOJI == CI_ROBOT_EMOJI
    for line in PARITY_CORPUS:
        assert is_attribution_line(line) == (find_attribution_lines(f"msg\n\n{line}") == [line]), line


def test_trailer_in_own_commit_is_reported(repo: Path) -> None:
    _commit(repo, "a", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "b", f"feat: x\n\n{TRAILER}")
    head = _git(repo, "rev-parse", "HEAD").strip()
    findings = find_attribution_trailers(base, _runner(repo))
    assert len(findings) == 1
    assert head.startswith(findings[0].sha)
    assert findings[0].trailer == TRAILER
    ok, report = check_attribution(base, _runner(repo))
    assert not ok
    assert findings[0].sha in report
    assert _git(repo, "rev-parse", "HEAD").strip() == head


def test_clean_branch_is_silent(repo: Path) -> None:
    _commit(repo, "a", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "b", "feat: clean")
    assert check_attribution(base, _runner(repo)) == (True, "")


def test_trailer_only_in_base_history_is_silent(repo: Path) -> None:
    _commit(repo, "a", f"old\n\n{TRAILER}")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "b", "feat: clean")
    assert check_attribution(base, _runner(repo)) == (True, "")


@pytest.mark.parametrize("prefix", ATTRIBUTION_PREFIXES)
def test_every_forbidden_prefix_is_detected_in_mixed_case(prefix: str) -> None:
    assert is_attribution_line(f"{prefix.upper()}: someone")
    assert is_attribution_line(f"{prefix}: someone")


def test_robot_emoji_footer_is_detected() -> None:
    assert is_attribution_line(ROBOT_FOOTER)


@pytest.mark.parametrize(
    ("value", "expected_strict"),
    [(None, True), ("1", True), ("0", False), ("false", False), ("no", False), ("off", False), ("maybe", True)],
)
def test_attribution_is_strict_default_and_opt_out(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected_strict: bool
) -> None:
    if value is None:
        monkeypatch.delenv(STRICT_ENV, raising=False)
    else:
        monkeypatch.setenv(STRICT_ENV, value)
    assert attribution_is_strict() is expected_strict


def test_strict_mode_refuses_by_default(repo: Path) -> None:
    _commit(repo, "a", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "b", f"feat: x\n\n{TRAILER}")
    ok, report = check_attribution(base, _runner(repo))
    assert not ok
    assert report


def test_opt_out_downgrades_the_verdict_to_a_warning(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _commit(repo, "a", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "b", f"feat: x\n\n{TRAILER}")
    monkeypatch.setenv(STRICT_ENV, "0")
    ok, report = check_attribution(base, _runner(repo))
    assert ok
    assert report


def test_comment_and_robot_emoji_only_lines_are_not_reported(repo: Path) -> None:
    _commit(repo, "a", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "b", "feat: x\n\n# co-authored-by: someone <someone@example.com>\n\U0001f916")
    assert find_attribution_trailers(base, _runner(repo)) == []


def test_missing_base_or_git_error_is_silent(repo: Path) -> None:
    _commit(repo, "a", "base")
    assert check_attribution(None, _runner(repo)) == (True, "")
    assert check_attribution("no-such-ref", _runner(repo)) == (True, "")


def test_allows_publish_refuses_by_default(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, "a", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "b", f"feat: x\n\n{TRAILER}")
    monkeypatch.delenv(STRICT_ENV, raising=False)
    assert attribution_allows_publish(base, _runner(repo)) is False
    assert "Attribution trailers found" in capsys.readouterr().err
    monkeypatch.setenv(STRICT_ENV, "0")
    assert attribution_allows_publish(base, _runner(repo)) is True


def test_non_anthropic_coauthor_is_reported(repo: Path) -> None:
    _commit(repo, "a", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "b", "feat: x\n\nCo-Authored-By: Claude Smith <claude@example.com>")
    findings = find_attribution_trailers(base, _runner(repo))
    assert len(findings) == 1
    assert findings[0].trailer == "Co-Authored-By: Claude Smith <claude@example.com>"


@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError("git missing"),
        RuntimeError("git log failed"),
        subprocess.CalledProcessError(1, ["git", "log"]),
    ],
)
def test_expected_git_runner_errors_return_empty(exc: Exception) -> None:
    def failing_runner(_args: list[str]) -> str:
        raise exc

    assert find_attribution_trailers("main", failing_runner) == []
    assert check_attribution("main", failing_runner) == (True, "")


def test_unexpected_git_runner_error_propagates() -> None:
    def broken_runner(_args: list[str]) -> str:
        raise TypeError("unexpected runner bug")

    with pytest.raises(TypeError, match="unexpected runner bug"):
        find_attribution_trailers("main", broken_runner)
    with pytest.raises(TypeError, match="unexpected runner bug"):
        check_attribution("main", broken_runner)
