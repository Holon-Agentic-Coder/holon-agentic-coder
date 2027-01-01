from __future__ import annotations

import pytest
from sandbox_executor.review_full_suite_command import FULL_SUITE
from sandbox_executor.review_scoped_guard import (
    GUARD_NOT_ACTIVE,
    PLAIN_FULL_SUITE_SEEN,
    GuardJudgement,
    judge_scoped_turn,
)

STARTED = {"event": "start", "argv": ["pytest"]}


@pytest.mark.parametrize(
    "command",
    [
        'bash -lc "echo \\"it\'s\\" u; uv run task test"',
        'sh -c "echo \\"it\'s\\" u; uv run task test"',
        'zsh -c "echo \\"it\'s\\" u; uv run task test"',
        'eval "echo \\"it\'s\\" u; uv run task test"',
        'bash -lc "bash -c \\"uv run task test\\""',
    ],
)
def test_escaped_double_quoted_inline_full_suite_is_refused_without_guard_record(command: str) -> None:
    assert judge_scoped_turn([command], ()) == GuardJudgement(FULL_SUITE, command, (GUARD_NOT_ACTIVE,))


@pytest.mark.parametrize(
    "command",
    [
        'bash -lc "echo \\"it\'s\\" u"',
        'sh -c "echo \\"it\'s\\" u"',
        'zsh -c "echo \\"it\'s\\" u"',
        'eval "echo \\"it\'s\\" u"',
        'bash -lc "git commit -m \\"it\'s; uv run task test\\""',
        'bash -lc "git commit -m \\"its; uv run task test\\""',
    ],
)
def test_escaped_double_quoted_non_test_inline_script_is_not_refused(command: str) -> None:
    assert judge_scoped_turn([command], ()) == GuardJudgement()


@pytest.mark.parametrize(
    "command",
    [
        'bash -lc "echo \\"it\'s\\" u; uv run pytest tests/test_a.py"',
        'sh -c "echo \\"it\'s\\" u; uv run pytest tests/test_a.py"',
        'zsh -c "echo \\"it\'s\\" u; uv run pytest tests/test_a.py"',
        'eval "echo \\"it\'s\\" u; uv run pytest tests/test_a.py"',
    ],
)
def test_escaped_double_quoted_targeted_inline_script_is_not_refused(command: str) -> None:
    assert judge_scoped_turn([command], ()) == GuardJudgement(flags=(GUARD_NOT_ACTIVE,))


@pytest.mark.parametrize(
    "command",
    [
        "bash -lc \"echo 'open; uv run task test\"",
        "bash -c \"echo 'open; uv run task test\"",
        "sh -c \"echo 'open; uv run task test\"",
        "zsh -c \"echo 'open; uv run task test\"",
        "eval \"echo 'open; uv run task test\"",
        "bash -lc \"uv run 'task test\"",
        "bash -lc \"uv run task test; echo 'open\"",
        "bash -c \"echo 'open; uv run pytest\"",
        "sh -c \"uv run 'pytest\"",
        "zsh -c \"uv run pytest; echo 'open\"",
        "eval \"echo 'open; uv run pytest\"",
    ],
)
def test_unreadable_inline_script_naming_full_suite_is_refused(command: str) -> None:
    assert judge_scoped_turn([command], ()) == GuardJudgement(FULL_SUITE, command, (GUARD_NOT_ACTIVE,))


@pytest.mark.parametrize(
    "command",
    [
        "bash -lc \"echo 'open; ls\"",
        "bash -lc \"echo 'open; uv run pytest tests/test_a.py\"",
        "sh -c \"echo 'open; ls\"",
        "eval \"echo 'open; uv run pytest tests/test_a.py\"",
    ],
)
def test_unreadable_inline_script_without_full_suite_is_not_refused(command: str) -> None:
    assert judge_scoped_turn([command], ()).reason is None


def test_top_level_unreadable_command_without_shell_or_eval_is_not_refused() -> None:
    assert judge_scoped_turn(["echo 'open; uv run task test"], ()) == GuardJudgement()


@pytest.mark.parametrize(
    "command",
    [
        'bash -lc "echo \\"it\'s\\" u; uv run task test"',
        'bash -lc "bash -c \\"uv run task test\\""',
        "bash -lc \"echo 'open; uv run task test\"",
        "eval \"echo 'open; uv run pytest\"",
    ],
)
def test_inline_full_suite_with_guard_record_is_only_flagged(command: str) -> None:
    assert judge_scoped_turn([command], (STARTED,)) == GuardJudgement(flags=(PLAIN_FULL_SUITE_SEEN,))
