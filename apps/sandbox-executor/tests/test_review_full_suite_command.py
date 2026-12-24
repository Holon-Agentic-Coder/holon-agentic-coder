from __future__ import annotations

import pytest
from sandbox_executor.review_full_suite_command import FULL_SUITE, command_refusal


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest",
        "uv run task test",
        "pytest",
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
        "npx jest",
        "npx vitest run",
        "npx -c jest",
        "npx --call=jest",
        "env -u X uv run pytest",
        "nohup pytest &",
        "nice pytest",
        "sudo pytest",
        "stdbuf -oL pytest",
        "uv --directory x run pytest",
        "make -C dir test",
        "bash -lc pytest",
        "sh -ec pytest",
        "uvx pytest",
        "uv tool run pytest",
        "make -d test",
        "make -t test",
        "make -j 4 test",
        "bash --norc -c 'uv run task test'",
        "bash -o pipefail -c 'pytest'",
        'bash --login -c "pytest"',
        "xargs pytest",
        "pytest -k ''",
        "pytest -k",
        "pytest -k 'not(slow)'",
        "pytest -k '(not slow)'",
        "pytest -k 'a or not b'",
        "pytest -c tests/conftest.py",
        "pytest -p tests/plugin.py",
        "pytest -o addopts= --rootdir tests/root.py",
        "npm test",
        "npm run test",
        "pnpm test",
        "yarn test",
        "bash <<EOF\npytest\nEOF",
    ],
)
def test_a_full_suite_command_is_refused(command: str) -> None:
    assert command_refusal(command) == FULL_SUITE


@pytest.mark.parametrize(
    ("command", "why"),
    [
        ('bash -c "$CMD"', "the -c script expands a variable or a command"),
        ("bash -c", "the -c script is missing"),
        ("pytest $TARGETS", "the test target expands a variable or a command"),
    ],
)
def test_a_command_whose_script_or_target_cannot_be_determined_is_refused(command: str, why: str) -> None:
    assert command_refusal(command) == f"could not be checked ({why})"


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn pytest",
        "git log --grep pytest",
        "pytest --help",
        "pytest --collect-only",
        "uv run pytest tests/a.py",
        "uv run pytest tests/a.py::t",
        "uv run pytest -k x",
        "uv run pytest -m smoke",
        "uv run pytest -k 'not slow and fast'",
        "command -v pytest",
        "command -V pytest",
        "cat <<EOF > notes.txt\npytest\nEOF",
        "cat <<-'EOF' > notes.txt\npytest\nEOF\ngit status",
        "npm test -- tests/a.test.ts",
        "npm install",
    ],
)
def test_a_harmless_or_targeted_command_is_not_refused(command: str) -> None:
    assert command_refusal(command) is None
