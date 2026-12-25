from __future__ import annotations

import pytest
from sandbox_executor.review_command_words import CANNOT_BE_JUDGED
from sandbox_executor.review_full_suite_command import FULL_SUITE, TEST_RUNNERS, command_refusal

STDLIB_RUNNER = TEST_RUNNERS[4]

REFUSED = [
    "cd apps/x\nuv run task test",
    "# run all\nuv run task test",
    "set -e\nuv run task test",
    "setsid pytest",
    "uv run coverage run -m pytest",
    "eval 'uv run pytest'",
    "if true; then uv run pytest; fi",
    "for x in 1; do pytest; done",
    "{ pytest; }",
    "! pytest",
    "flock /tmp/l pytest",
    "ionice pytest",
    "chrt 1 pytest",
    "unbuffer pytest",
    "script -q /dev/null pytest",
    f"python -m {STDLIB_RUNNER}",
    "tox",
    "nox",
    "uv run task test-unit",
    "uv run pytest tests/*.py",
    "uv run pytest tests # tests/a.py",
    "uv run pytest tests/conftest.py",
    "echo pytest | bash",
    "p=pytest; $p",
    "$(which pytest)",
    "bash <<'EOF'\nuv run pytest\nEOF",
    "python - <<'EOF'\nimport pytest\npytest.main()\nEOF",
    "cat > run.sh <<'EOF'\nuv run task test\nEOF\nbash run.sh",
    "uv run pytest",
    "uv run task test",
    "pytest",
    'pytest -n auto --dist worksteal -m "not integration_test and not stress"',
    "pytest -k 'not (a or b)'",
    "pytest -k '(not a) and not b'",
    "uv run pytest -k'not stress'",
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
    "xargs pytest",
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
    "command -v pytest",
]

NOT_REFUSED = [
    "cat > report.md <<'EOF'\nran (uv run task test) no\nEOF",
    "cat > report.md <<'EOF'\nThe reviewer didn't run pytest.\nEOF",
    "uv run python - <<'EOF'\nprint(1)\nEOF",
    "grep pytest src",
    "cd apps/x && uv run pytest tests/test_a.py 2>&1 | tail -5",
    "grep -rn pytest",
    "git log --grep pytest",
    "pytest --help",
    "pytest --collect-only",
    "uv run pytest tests/test_a.py",
    "uv run pytest tests/test_a.py::t",
    "uv run pytest 'tests/test_a.py::test_x[a b]'",
    "uv run pytest -k x",
    "uv run pytest -m smoke",
    "uv run pytest -msmoke",
    "uv run --frozen pytest tests/test_a.py -q -n auto --dist worksteal --tb=short",
    "pytest -k 'reviewer and not stress' -x",
    "make -C test lint",
    "xargs -0 grep -l pytest",
    "env -i grep -rn pytest src",
]

HARMLESS = [
    "grep -rn pytest",
    "git log --grep pytest",
    "pytest --help",
    "pytest --collect-only",
    "uv run pytest -k x",
    "uv run pytest -m smoke",
    "cat <<'EOF' > notes.txt\npytest\nEOF",
    "npm install",
    "npm run build",
    "pytest -k 'a and not b'",
    "pytest -k '(a or b) and not c'",
    "echo $((1<<2))",
    "make -C test lint",
    "task --dir test lint",
    'python -c "print(1)"',
    "npm exec eslint",
    "xargs -0 grep -l pytest",
    "env -i grep -rn pytest src",
    "bash <<EOF\ngrep -rn pytest src\nEOF",
    "python - <<EOF\nprint(1)\nEOF",
    "bash scripts/check.sh",
    "python --version",
    "python3 -V",
    "uv run python --version",
    "bash --version",
    "bash -h",
    "python tool.py - < in.txt",
    "python -W ignore tool.py",
    "bash -o pipefail scripts/check.sh",
    "bash -- scripts/check.sh",
    "python -m pip --version",
    'grep -rn "<<EOF" src',
    "grep -rn '<<EOF' scripts/",
    'rg -n "cat <<EOF" .',
    'git log -S "<<EOF"',
    "echo '<<X'",
    "poetry install",
    "hatch run lint",
    "pipx run ruff check",
    "watch git status",
    'parallel ::: "git status" "ruff check"',
    "hatch test tests/a.py",
    "pdm run lint",
    "poetry install --with test",
    "pdm install -G test",
    "hatch env create test",
    "pdm run -p test lint",
    "hatch -e test run lint",
    'watch -n 5 "git status"',
    'watch -d "git status"',
    'watch -n2 "git status"',
    "pdm run -- lint",
    "coverage report",
    "python -Im pip --version",
    "python -m",
    "function t { git status; }; t",
]


PYTEST_SPELLINGS = [
    "py.test",
    "uv run py.test",
    "python -m pytest",
    "python3 -m py.test",
    "uv run python -m pytest",
    "uvx py.test",
    "uv tool run py.test",
    ".venv/bin/pytest",
    "/usr/local/bin/py.test",
    ".venv/bin/python -m pytest",
]


@pytest.mark.parametrize("selection", ["", " tests/test_a.py", " -k a"])
@pytest.mark.parametrize("spelling", PYTEST_SPELLINGS)
def test_every_pytest_spelling_but_the_plain_form_is_a_refused_full_suite_run(spelling: str, selection: str) -> None:
    assert command_refusal(f"{spelling}{selection}") == FULL_SUITE


@pytest.mark.parametrize("command", REFUSED)
def test_a_command_outside_the_allow_rule_is_refused(command: str) -> None:
    assert command_refusal(command) is not None


@pytest.mark.parametrize("command", NOT_REFUSED)
def test_a_read_only_or_plain_form_command_is_not_refused(command: str) -> None:
    assert command_refusal(command) is None


@pytest.mark.parametrize("command", ["uv run task test", "pytest tests/", "command -v pytest"])
def test_a_full_suite_run_is_named_as_such(command: str) -> None:
    assert command_refusal(command) == FULL_SUITE


@pytest.mark.parametrize("command", ['bash -c "$CMD"', "eval $CMD", "cat run.sh | bash", "echo 'unbalanced"])
def test_a_script_that_cannot_be_determined_is_refused_as_cannot_be_judged(command: str) -> None:
    reason = command_refusal(command)
    assert reason is not None and reason.startswith(CANNOT_BE_JUDGED)


@pytest.mark.parametrize("command", HARMLESS)
def test_a_harmless_or_targeted_command_is_not_refused(command: str) -> None:
    assert command_refusal(command) is None
