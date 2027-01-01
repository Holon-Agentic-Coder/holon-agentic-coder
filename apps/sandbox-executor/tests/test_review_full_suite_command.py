from __future__ import annotations

import pytest
from sandbox_executor.review_full_suite_command import (
    PYTEST_RUN,
    TEST_TASK_RUN,
    acting_segments,
    kind_of_test_run,
    runs_full_suite,
)

SPELLINGS = [
    "pytest",
    "py.test",
    "python -m pytest",
    "python -mpytest",
    "python3 -m py.test",
    "uv run pytest",
    "uv run py.test",
    "uv run python -m pytest",
    "uvx pytest",
    "uvx py.test",
    "uv tool run py.test",
    ".venv/bin/pytest",
    "/usr/local/bin/py.test",
    ".venv/bin/python -m pytest",
]

PLAIN_FULL_SUITE = [
    "uv run task test",
    'pytest -n auto --dist worksteal -m "not integration_test and not stress"',
    "pytest tests/",
    "pytest apps/sandbox-executor/tests",
    "uv run pytest > /tmp/out.txt 2>&1",
    "uv run task test > /tmp/log",
    "uv run pytest --deselect tests/a.py::t",
    'uv run pytest -k "not stress"',
    "uv run pytest --lf",
    "timeout -s KILL 600 uv run pytest",
    "uv run --frozen task test",
    "uv run --with x task test",
    "bash -c 'uv run task test'",
    "bash -lc pytest",
    "eval 'uv run pytest'",
    "env -u X uv run pytest",
    "nohup pytest &",
    "nice pytest",
    "sudo pytest",
    "xargs pytest",
    "make -C dir test",
    "make -j 4 test",
    "cd apps/x\nuv run task test",
    "# run all\nuv run task test",
    "set -e\nuv run task test",
    "if true; then uv run pytest; fi",
    "for x in 1; do pytest; done",
    "{ pytest; }",
    "! pytest",
    "uv run task test-unit",
    "uv run pytest tests/*.py",
    "uv run pytest tests/conftest.py",
    "npm test",
    "pnpm run test",
    "uv run pytest -k a -k ''",
    "PYTEST_ADDOPTS='-k a' uv run pytest -k ''",
]

NOT_PLAIN_FULL_SUITE = [
    "grep pytest src",
    "grep -rn pytest",
    "git log --grep pytest",
    "find . -name 'test_*.py'",
    "which pytest",
    "stat pytest.ini",
    "command -v pytest",
    "echo pytest | grep py",
    "timeout 600 uv run pytest tests/test_a.py",
    "pytest --help",
    "pytest --collect-only",
    "uv run pytest -k x",
    "uv run pytest -m smoke",
    "uv run pytest -k '' -ka",
    "PYTEST_ADDOPTS='-k a' uv run pytest",
    "make -C test lint",
    "task --dir test lint",
    "cd apps/x && uv run pytest tests/test_a.py 2>&1 | tail -5",
    "cat > report.md <<'EOF'\nran (uv run task test) no\nEOF",
    "uv run python - <<'EOF'\nprint(1)\nEOF",
    "npm install",
    "echo 'unbalanced",
]


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_every_pytest_spelling_without_a_selection_is_a_plain_full_suite_command(spelling: str) -> None:
    assert any(map(runs_full_suite, acting_segments(spelling)))


@pytest.mark.parametrize("selection", [" tests/test_a.py", " tests/test_a.py::test_x", " -k a", " -m smoke"])
@pytest.mark.parametrize("spelling", SPELLINGS)
def test_every_pytest_spelling_with_a_selection_is_not_a_plain_full_suite_command(
    spelling: str, selection: str
) -> None:
    (words,) = acting_segments(f"{spelling}{selection}")
    assert not runs_full_suite(words) and kind_of_test_run(words) == PYTEST_RUN


@pytest.mark.parametrize("command", PLAIN_FULL_SUITE)
def test_a_plain_full_suite_command_or_test_task_is_recognised(command: str) -> None:
    assert any(map(runs_full_suite, acting_segments(command)))


@pytest.mark.parametrize("command", NOT_PLAIN_FULL_SUITE)
def test_a_mention_or_a_narrowed_run_is_not_a_plain_full_suite_command(command: str) -> None:
    assert not any(map(runs_full_suite, acting_segments(command)))


@pytest.mark.parametrize("command", ["grep -rn pytest", "which pytest", "echo uv run task test", "npm install"])
def test_a_command_that_only_mentions_a_test_runner_shows_no_test_run(command: str) -> None:
    assert all(kind_of_test_run(words) is None for words in acting_segments(command))


@pytest.mark.parametrize("command", ["uv run task test", "make -C apps/x test-unit", "npm run test", "bun test"])
def test_a_test_task_is_a_test_run(command: str) -> None:
    assert [kind_of_test_run(words) for words in acting_segments(command)] == [TEST_TASK_RUN]


def test_read_only_segments_and_heredoc_bodies_do_not_act() -> None:
    command = "grep -n x a.py | head -3\ncat > notes.md <<'EOF'\nuv run pytest\nEOF\nbash -c 'env -u X pytest'"
    assert acting_segments(command) == [["bash", "-c", "env -u X pytest"], ["env", "-u", "X", "pytest"]]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('pytest -k "a\\"b"', [["pytest", "-k", 'a"b']]),
        ('pytest -k "a\\\\b"', [["pytest", "-k", "a\\b"]]),
        ('pytest -k "a\\$b"', [["pytest", "-k", "a$b"]]),
        ('pytest -k "a\\`b"', [["pytest", "-k", "a`b"]]),
        ('pytest -k "a\\\nb"', [["pytest", "-k", "ab"]]),
    ],
)
def test_double_quotes_unescape_only_posix_special_characters(command: str, expected: list[list[str]]) -> None:
    assert acting_segments(command) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('pytest -k "a\\.b"', [["pytest", "-k", "a\\.b"]]),
        ('pytest -k "a\\nb"', [["pytest", "-k", "a\\nb"]]),
        ('pytest -k "a\\tb"', [["pytest", "-k", "a\\tb"]]),
    ],
)
def test_double_quotes_keep_non_special_backslashes(command: str, expected: list[list[str]]) -> None:
    assert acting_segments(command) == expected


def test_single_quoted_script_is_kept_verbatim_and_still_finds_its_test_run() -> None:
    command = 'bash -lc \'echo "it\\"s" u; uv run task test\''
    assert acting_segments(command) == [
        ["bash", "-lc", 'echo "it\\"s" u; uv run task test'],
        ["uv", "run", "task", "test"],
    ]


@pytest.mark.parametrize(
    "command",
    [
        "bash -lc \"echo 'open; uv run task test\"",
        "bash -lc \"uv run 'task test\"",
        "bash -lc \"uv run task test; echo 'open\"",
        "sh -c \"echo 'open; uv run pytest\"",
        "zsh -c \"uv run 'pytest\"",
        "eval \"uv run pytest; echo 'open\"",
    ],
)
def test_unreadable_inline_script_with_full_suite_command_emits_full_suite_segment(command: str) -> None:
    assert any(map(runs_full_suite, acting_segments(command)))


@pytest.mark.parametrize(
    "command",
    [
        "bash -lc \"echo 'open; ls\"",
        "bash -lc \"echo 'open; uv run pytest tests/test_a.py\"",
        "eval \"echo 'open; uv run pytest -k smoke\"",
    ],
)
def test_unreadable_inline_script_without_full_suite_command_emits_no_full_suite_segment(command: str) -> None:
    assert not any(map(runs_full_suite, acting_segments(command)))


def test_top_level_unreadable_command_without_shell_or_eval_returns_no_segments() -> None:
    assert acting_segments("echo 'open; uv run task test") == []
