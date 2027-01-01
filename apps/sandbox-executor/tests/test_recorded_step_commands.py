from __future__ import annotations

import itertools
import json
import logging
import shlex
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor import agy_tool_arguments
from sandbox_executor.flow_observability import (
    NOT_MEASURED,
    build_turn_record,
    default_observability_log_path,
    record_turn_observability,
)
from sandbox_executor.redaction import REDACTION_MARKER
from sandbox_executor.review_scoped_guard import REMOVED_GUARD
from sandbox_executor.review_turn_trace import (
    SCOPED_REVIEW,
    UNMEASURED_REFUSAL,
    full_suite_refusal,
    log_scoped_turns,
    logger,
)
from sandbox_executor.turns import TurnConfig, TurnResult

from tests.review_scoped_fixtures import agy_event, claude_event, recorded_calls, scoped_refusal
from tests.review_scoped_fixtures import codex_event as _codex_run
from tests.review_scoped_fixtures import random_text as _random_text

TARGETED = "uv run pytest tests/test_app.py"
FULL_SUITE = "uv run task test"
HARMLESS = "git status"
REFUSAL = "scoped review ran the full test suite"
ONE_COMMAND_KEYS = {"kind", "tool", "duration_seconds", "command", "files", "argument_keys"}


_agy_run = partial(agy_event, 1, "run_command")
_claude_run = partial(claude_event, "Bash")


def _generic_run(**arguments: Any) -> dict[str, Any]:
    return {"type": "tool_call", "tool_name": "shell", "input": arguments}


def _update(step: int = 1, **fields: Any) -> dict[str, Any]:
    return {"event": "step_update", "step_update": {"step_index": step, "step_type": "tool", "state": "DONE", **fields}}


def _commands(*events: dict[str, Any]) -> list[list[str]]:
    return [[call["command"], *call.get("further_commands", ())] for call in recorded_calls(*events)]


RUNNERS = pytest.mark.parametrize("run", [_claude_run, _codex_run, _agy_run, _generic_run])
Runner = Callable[..., dict[str, Any]]


@RUNNERS
def test_a_list_command_is_recorded_as_its_quoted_words(run: Runner) -> None:
    value = _random_text("flag value")
    assert _commands(run(command=["uv", "run", "task", "test"])) == [[FULL_SUITE]]
    assert _commands(run(command=["bash", "-lc", FULL_SUITE])) == [[f"bash -lc '{FULL_SUITE}'"]]
    assert _commands(run(command=["curl", "--token", f"{value} b", "x"])) == [[f"curl --token '{REDACTION_MARKER}' x"]]
    assert _commands(run(command=["curl", f"--token={value} b"])) == [[f"curl '--token={REDACTION_MARKER}'"]]


@pytest.mark.parametrize("name", ["DB_PASSWORD", "API_KEY", "--db-password", "-Dapp.password"])
@pytest.mark.parametrize("rest", [" horse {value}", ",{value}", "&{value}", "; {value}", "\n{value}", ' "{value}" b'])
def test_an_assigned_value_of_a_list_word_is_masked_whole(name: str, rest: str) -> None:
    value = _random_text("assigned value")
    word = f"{name}={value}{rest.replace('{value}', value)}"
    assert _commands(_codex_run(command=["env", word, "ls"])) == [[f"env '{name}={REDACTION_MARKER}' ls"]]


@pytest.mark.parametrize(
    "start",
    [
        "--env=DB_PASSWORD=",
        "--build-arg=API_KEY=",
        "--set=db.password=",
        "--set=image.tag=1,db.password=",
        "--from-literal=password=",
        '--env="DB_PASSWORD=',
    ],
)
@pytest.mark.parametrize("rest", [" {value}", ",{value}", "&{value}", "=a {value}"])
def test_an_assigned_value_behind_an_option_is_masked_whole(start: str, rest: str) -> None:
    value = _random_text("assigned value behind an option")
    word = f"{start}{value}{rest.replace('{value}', value)}"
    assert _commands(_codex_run(command=["docker", word, "ls"])) == [[f"docker '{start}{REDACTION_MARKER}' ls"]]


def test_a_flag_in_a_setting_of_a_list_leaves_the_test_file_after_its_value() -> None:
    value = _random_text("flag value in a setting")
    event = _codex_run(command=["env", f"PYTEST_ADDOPTS=--token={value} tests/test_app.py", "uv", "run", "pytest"])
    setting = f"PYTEST_ADDOPTS=--token={REDACTION_MARKER} tests/test_app.py"
    assert _commands(event) == [[f"env '{setting}' uv run pytest"]]
    assert scoped_refusal(event) is None


@pytest.mark.parametrize(
    "shell", [["bash", "-lc"], ["env", "A=1", "sh", "-c"], ["bash", "-o", "pipefail", "-c"], ["eval"]]
)
def test_an_assigned_value_in_a_script_hides_no_run_after_it(shell: list[str]) -> None:
    event = _codex_run(command=[*shell, f"DB_PASSWORD={_random_text('assigned in a script')} {FULL_SUITE}"])
    assert _commands(event) == [[shlex.join([*shell, f"DB_PASSWORD={REDACTION_MARKER} {FULL_SUITE}"])]]
    reason = scoped_refusal(event)
    assert reason is not None and reason.startswith(f"{REFUSAL}: ")


@pytest.mark.parametrize("words", [["{script}", "--x"], ["A=1", "{script}"], ["ls;", "{script}", ";", "ls"]])
def test_every_word_after_eval_is_script(words: list[str]) -> None:
    script = f"DB_PASSWORD={{}} {FULL_SUITE}"
    spelled = [
        ["eval", *(word.replace("{script}", script.format(value)) for word in words)]
        for value in (_random_text("assigned for eval"), REDACTION_MARKER)
    ]
    event = _codex_run(command=spelled[0])
    assert _commands(event) == [[shlex.join(spelled[1])]]
    assert scoped_refusal(event) is not None


@RUNNERS
@pytest.mark.parametrize("words", [[], ["", " "], ["uv", 1], 42])
def test_a_value_that_is_no_list_of_words_is_no_command(run: Runner, words: Any) -> None:
    assert _commands(run(command=words)) == [[""]]


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (["-H", "password:", "{value}"], "-H password: '{mask}'"),
        (["-H", "password:", "{value} b"], "-H password: '{mask}'"),
        (["-H", "password:", "'{value} b"], "-H password: '{mask}'"),
        (["-H", "my password:", "{value}"], "-H 'my password:' '{mask}'"),
        (["-H", "Authorization: Bearer", "{value}"], "-H 'Authorization: Bearer' '{mask}'"),
        (["--data", "a&token=", "{value} b"], "--data 'a&token=' '{mask}'"),
        (["password", ":", "{value}", "x"], "password : '{mask}' x"),
        (["password", "={value} b"], "password '{mask}'"),
        (['API_KEY="{value}', '{value}"', "x"], "'API_KEY=\"{mask}\"' '{mask}' x"),
        (["API_KEY='{value}", "{value}'", "x"], "'API_KEY='\"'\"'{mask}'\"'\"'' '{mask}' x"),
        (['API_KEY="{value}', *["{value}"] * 3, '{value}"'], "'API_KEY=\"{mask}\"'" + " '{mask}'" * 4),
        (['API_KEY="{value}', '"{value} password:', "x"], "'API_KEY=\"{mask}\"' '{mask} password:' '{mask}'"),
        (["password:", '"{value}', '{value}"', "x"], "password: '{mask}' '{mask}' x"),
        (["password", ':"{value}', '{value}"', "x"], "password ':\"{mask}\"' '{mask}' x"),
        (['--token="{value}', '{value}"', "x"], "'--token={mask}' '{mask}' x"),
        (["--token", '"{value}', '{value}"', "x"], "--token '{mask}' '{mask}' x"),
        (["--token", " -{value}", "x"], "--token '{mask}' x"),
        (["--token", "-v"], "--token '{mask}'"),
        (["# don't\n--token \"{value}", '{value}"'], """'# don'"'"'t\n--token {mask}' '{mask}'"""),
        (['Bearer "{value}', '{value}"'], "'Bearer {mask}' '{mask}'"),
        (['Bearer "{value}"', '{"api_key": "{value}"}'], """'Bearer {mask}' '{"api_key": "{mask}"}'"""),
        (['--token="{value}', '{"api_key": "{value}"}'], """'--token={mask}' '{mask}key: "{mask}"}'"""),
    ],
)
def test_a_value_that_spans_two_words_of_a_list_is_masked(words: list[str], expected: str) -> None:
    value = _random_text("spanning value")
    listed = [word.replace("{value}", value) for word in words]
    masked = expected.replace("{mask}", REDACTION_MARKER)
    assert _commands(_codex_run(command=["curl", *listed])) == [[f"curl {masked}"]]


@pytest.mark.parametrize(
    "words",
    [
        ["-d", '{"user":"a', 'b","password":"{value}', '{value}"}', "url"],
        ["-d", '{"note":"a', "it's", 'b","x":"c', 'd","token":"{value}', '{value}","api_key":"{value}', '{value}"}'],
        ["-d", '{"note":"a', '\\"b\\"', 'c","token":"', '{value}"}'],
        ['-H "Accept: json" -H Authorization:Bearer "{value}', '{value}"'],
        ['-H "Accept:', 'json" -H Authorization:Bearer "{value}', '{value}"'],
        ['"x" https://host/?a=1&token="{value}', '{value}"'],
        ["-H", 'X-A: "a", Authorization: Bearer "{value}', '{value}"'],
        ['--token "{value}', '{value}"{value}password={value}'],
        ['--token "{value}', '{value}"{value}.{value}password={value}'],
        ["--token=a'{value}", "{value}'"],
        ["--token", "a'{value}", "{value}'"],
        ["'x' API_KEY=a'{value}", "{value}'"],
        ['5" wide', '"a" --token "{value}', '{value}"'],
        ["don't --token \"{value} it's", '{value}"'],
        ['--token "{value} \\"x', '{value}"'],
        ['--token "{value}', 'x\\"{value}"'],
        ['--token \\"{value}', '{value}\\" url'],
        ['token=\\"{value}', '{value}" url'],
    ],
)
def test_no_part_of_a_split_value_is_recorded_whatever_quotes_stand_before_it(words: list[str]) -> None:
    value = _random_text("split value")
    ((command,),) = _commands(_codex_run(command=["curl", *(word.replace("{value}", value) for word in words)]))
    assert value not in command and REDACTION_MARKER in command


@pytest.mark.parametrize("words", [['say "a', 'b"'], ['API_KEY="', "x"], ['password: "a\nb', 'c"']])
def test_words_without_a_split_value_stay_readable(words: list[str]) -> None:
    assert _commands(_codex_run(command=["echo", *words])) == [[shlex.join(["echo", *words])]]


@pytest.mark.parametrize("before", [[], ['5" wide', "don't"]], ids=["alone", "after-open-quotes"])
@pytest.mark.parametrize("later", ['"q"', 'a"b', 'a "b" c', "'q'", "a's"])
@pytest.mark.parametrize(
    "quoted",
    [
        'curl --token "{value}" url',
        "curl --token '{value}' url",
        "curl --token=a'{value}' url",
        'curl --token "{value}\'s" url',
        "# don't\ncurl --token '{value}' url",
        'sh -c "curl --token {value} url"',
        'API_KEY="{value}" curl url',
        'echo Bearer "{value}" url',
        "grep -rnE'token=' src",
        'cut -d\'"\' -f2 f; grep "token=" f',
        'awk -F\'"\' 1 f; grep "token=" f',
        '# 5" wide\ngrep "token=" f',
        "# don't\ncut -d'\"' -f2 f; grep \"token=\" f",
        "cat src'/a 1'; grep 'token=' f",
        "sed 's/\"token=\"//' f",
        'echo \\"; grep "token=" f',
    ],
)
def test_a_complete_quoted_value_hides_no_command_after_it(quoted: str, later: str, before: list[str]) -> None:
    value = _random_text("complete value")
    script = quoted.replace("{value}", value)
    for run, refused in ((FULL_SUITE, True), (TARGETED, False)):
        words = ["bash", "-lc", f"{script}; {run}", "_", later]
        ((command,),) = _commands(_codex_run(command=[*before, *words]))
        assert run in command and value not in command
        assert (scoped_refusal(_codex_run(command=words)) is not None) is refused


HIDING_STARTS = (
    'grep -rn "Bearer {value}" src',
    "curl -H 'Authorization: Bearer {value}' url",
    'curl "https://host/?token={value}"',
    "curl 'https://host/?a=1&token={value}' -o out",
    'grep "--api-key {value}" src',
    'sh -c "curl --token={value}"',
    "echo 'Bearer \"{value}\"'",
    'git commit -m "a Bearer {value}"',
    "export API_KEY={value}",
    "curl https://host/?token={value}",
    'curl --token "{value}"',
    "(curl --token {value})",
    "# don't\ncurl -H 'Bearer {value}'",
    "API_KEY=({value} b) x",
    "deploy --auth-token \\ \n{value}",
    "echo --password",
    'grep "token=" "f"',
)


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("start", HIDING_STARTS)
def test_a_masked_value_hides_no_test_run_after_it(start: str, listed: bool) -> None:
    value = _random_text("value before a run")
    for operator, run in itertools.product((" && ", "; ", ";", "\n", " || "), (FULL_SUITE, f'{FULL_SUITE} "x"')):
        script = f"{start.replace('{value}', value)}{operator}{run}"
        event = _codex_run(command=["bash", "-lc", script] if listed else script)
        reason = scoped_refusal(event)
        assert reason is not None and reason.startswith(f"{REFUSAL}: "), script
        assert value not in str(_commands(event)), script


def test_a_text_masked_in_place_keeps_its_quotes_and_operators() -> None:
    value = _random_text("value in a rebuilt text")
    script = f"curl -H 'Bearer {value}' url && {FULL_SUITE}; export API_KEY={value}; ls > out"
    masked = f"curl -H 'Bearer {REDACTION_MARKER}' url && {FULL_SUITE}; export API_KEY={REDACTION_MARKER}; ls > out"
    assert _commands(_codex_run(command=script)) == [[masked]]


@pytest.mark.parametrize(
    "command",
    [
        ["env", "GH_TOKEN=", "uv", "run", "task", "test"],
        ["env", "A=1", "GH_TOKEN=", *FULL_SUITE.split()],
        ["make", "API_KEY=", "test"],
        ["bash", "-lc", f"GH_TOKEN= {FULL_SUITE}"],
        ["bash", "-lc", f"env GH_TOKEN= {FULL_SUITE}"],
        f"GH_TOKEN= {FULL_SUITE}",
    ],
)
def test_an_empty_assignment_never_claims_the_program_after_it(command: str | list[str]) -> None:
    text = command if isinstance(command, str) else shlex.join(command)
    assert _commands(_codex_run(command=command)) == [[text]]
    reason = scoped_refusal(_codex_run(command=command))
    assert reason is not None and reason.startswith(f"{REFUSAL}: ")


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize(
    ("words", "refused"),
    [
        (["make", "-C", "apps/bearer", "test"], True),
        (["env", "AUTH_KIND=bearer", *FULL_SUITE.split()], True),
        (["uv", "run", "pytest", "-m", "not bearer", "tests/test_app.py"], False),
        (["uv", "run", "pytest", "-m", "not bearer", "-k", "login"], False),
        (["env", "AUTH_KIND=bearer", *TARGETED.split()], False),
    ],
)
def test_a_word_that_ends_in_a_key_name_claims_no_word_the_scoped_check_reads(
    words: list[str], refused: bool, listed: bool
) -> None:
    event = _codex_run(command=words if listed else shlex.join(words))
    assert _commands(event) == [[shlex.join(words)]]
    assert (scoped_refusal(event) is not None) is refused


@pytest.mark.parametrize("setting", ["SUDO_PROMPT=Enter password:", "PYTHONPATH=/work/src/auth:", "X=auth:"])
@pytest.mark.parametrize(
    ("run", "refused"),
    [
        (FULL_SUITE, True),
        ("make test", True),
        ("python -m pytest", True),
        (f"sudo {FULL_SUITE}", True),
        (f"A=1 {FULL_SUITE}", True),
        (TARGETED, False),
    ],
)
def test_a_setting_that_ends_in_a_colon_key_claims_no_word_up_to_the_program(
    setting: str, run: str, refused: bool
) -> None:
    words = ["env", setting, *run.split()]
    event = _codex_run(command=words)
    assert _commands(event) == [[shlex.join(words)]]
    assert (scoped_refusal(event) is not None) is refused


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("setting", ["PYTHONPATH=/work/src/auth:", "A=1 X=auth:", "env X=auth:", "ls; X=auth:"])
@pytest.mark.parametrize(
    ("run", "refused"),
    [
        (FULL_SUITE, True),
        ("make test", True),
        ("python -m pytest", True),
        (f"sudo {FULL_SUITE}", True),
        (TARGETED, False),
    ],
)
def test_a_colon_key_of_a_setting_in_a_script_claims_no_test_program(
    setting: str, run: str, refused: bool, listed: bool
) -> None:
    script = f"{setting} {run}"
    event = _codex_run(command=["bash", "-lc", script] if listed else script)
    assert _commands(event) == [[shlex.join(["bash", "-lc", script]) if listed else script]]
    assert (scoped_refusal(event) is not None) is refused


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize(
    "shape",
    [
        "echo 'a\nb'; {}",
        'git commit -m "fix\n\nit\'s done"; {}',
        "cat <<'EOF'\nit's text\nEOF\n{}",
        "bash -c '{}'",
        "ls\nbash -c 'ls\n{}'",
        "eval '{}'",
    ],
)
@pytest.mark.parametrize(("run", "refused"), [(FULL_SUITE, True), ("make test", True), (TARGETED, False)])
def test_a_colon_key_claims_no_test_program_behind_or_inside_a_quote(
    shape: str, run: str, refused: bool, listed: bool
) -> None:
    script = shape.format(f"X=auth: {run}")
    event = _codex_run(command=["bash", "-lc", script] if listed else script)
    assert _commands(event) == [[shlex.join(["bash", "-lc", script]) if listed else script]]
    assert (scoped_refusal(event) is not None) is refused


@pytest.mark.parametrize("shape", ["echo 'a\nb'; {}", "bash -c '{}'"])
def test_a_value_after_a_colon_key_behind_or_inside_a_quote_is_masked(shape: str) -> None:
    script = shape.format(f"make lint X=password: test{_random_text('value beside a quote')}")
    masked = shape.format(f"make lint X=password: {REDACTION_MARKER}")
    assert _commands(_codex_run(command=script)) == [[masked]]


@pytest.mark.parametrize("line", ["pytest --token tests/test_a{}.py", f"X=auth: {FULL_SUITE} {{}}"])
def test_the_scoped_check_reads_a_text_full_of_keys_only_a_few_times(
    line: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[int] = []
    reading = agy_tool_arguments.scoped_reading

    def counted(command: str) -> tuple[str | None, list[bool], list[str | bool]]:
        read.append(len(command))
        return reading(command)

    monkeypatch.setattr(agy_tool_arguments, "scoped_reading", counted)
    script = "\n".join(line.format(number) for number in range(200))
    assert len(_commands(_codex_run(command=script))) == 1
    assert 0 < sum(read) < 40 * len(script)


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize(
    "start", ["make lint X=password: test{value}", "cat <<'EOF'\nX=password: {value}\nEOF", "X=password: {value}"]
)
def test_a_value_after_a_colon_key_in_a_script_is_masked_beside_a_test_program(start: str, listed: bool) -> None:
    value = _random_text("value beside a test program")
    script = f"{start.replace('{value}', value)}\nX=auth: {FULL_SUITE}"
    event = _codex_run(command=["bash", "-lc", script] if listed else script)
    ((command,),) = _commands(event)
    assert value not in command and f"X=auth: {FULL_SUITE}" in command
    assert scoped_refusal(event) is not None


@pytest.mark.parametrize("run", [["env", "AUTH_KIND=bearer", *FULL_SUITE.split()], ["make", "-C", "bearer", "test"]])
def test_a_header_value_beside_a_suite_run_is_still_masked_in_a_list(run: list[str]) -> None:
    value = _random_text("header value beside a run")
    words = [*run, "-H", "Authorization: Bearer", value]
    masked = [*words[:-1], REDACTION_MARKER]
    assert _commands(_codex_run(command=words)) == [[shlex.join(masked)]]


@pytest.mark.parametrize("run", [["make", "login"], ["task", "call", "--", "-H"]])
@pytest.mark.parametrize(
    "key",
    [
        ["password:"],
        ["my password:"],
        ["password", ":"],
        ["Authorization: Bearer"],
        ["Authorization:", "Bearer"],
        ["Authorization:Bearer"],
    ],
)
def test_a_value_after_a_colon_key_is_masked_when_it_reads_like_a_test_task(run: list[str], key: list[str]) -> None:
    value = f"test-{_random_text('value like a test task')}"
    event = _codex_run(command=[*run, *key, value])
    assert _commands(event) == [[shlex.join([*run, *key, REDACTION_MARKER])]]
    assert str(scoped_refusal(event)).startswith(f"{REFUSAL}: ")


@pytest.mark.parametrize("first", ["bearer", "token:", "Authorization: Bearer", "--token"])
@pytest.mark.parametrize("key", ["token:", "password:", "Authorization: Bearer", "auth=", "password|:", "password|="])
def test_a_key_masked_as_a_value_still_masks_the_word_after_it(first: str, key: str) -> None:
    value, (name, *sign) = _random_text("value after a masked key"), key.split("|")
    masked = shlex.join(["cli", first, REDACTION_MARKER, *sign, REDACTION_MARKER, "url"])
    assert _commands(_codex_run(command=["cli", first, name, *sign, value, "url"])) == [[masked]]


@pytest.mark.parametrize("words", [["export", "API_KEY="], ["http", "POST", "url", "password="], ["echo", "API_KEY="]])
def test_a_value_after_an_empty_assignment_that_starts_no_program_is_masked(words: list[str]) -> None:
    value = _random_text("value after an empty assignment")
    masked = f"{' '.join(words)} {REDACTION_MARKER}"
    assert _commands(_codex_run(command=[*words, value])) == [[f"{' '.join(words)} '{REDACTION_MARKER}'"]]
    script = f"{' '.join(words)} {value}; {FULL_SUITE}"
    for command in (script, ["bash", "-lc", script]):
        assert f"{masked}; {FULL_SUITE}" in _commands(_codex_run(command=command))[0][0]


HIDING_SCRIPTS = (
    ("X=('a)' b); export API_KEY={value}; {run}", "X=('a)' b); export API_KEY={mask}; {run}"),
    (
        "FILES=(a # don't drop\n b); export API_KEY={value};{run}",
        "FILES=(a # don't drop\n b); export API_KEY={mask};{run}",
    ),
    (
        "FILES=(\n a.py # don't lint\n)\ncurl -H 'Authorization: Bearer {value}' url; {run}",
        "FILES=(\n a.py # don't lint\n)\ncurl -H 'Authorization: Bearer {mask}' url; {run}",
    ),
    (
        "cat > .env <<'EOF'\nDB_PASSWORD={value};{value}|{value}\nEOF\nexport API_KEY={value};{run}",
        "cat > .env <<'EOF'\nDB_PASSWORD={mask};{mask}|{mask}\nEOF\nexport API_KEY={mask};{run}",
    ),
    (
        "cat <<'EOF'\nit's text\nEOF\ncurl -H 'Bearer {value}'; {run}",
        "cat <<'EOF'\nit's text\nEOF\ncurl -H 'Bearer {mask}'; {run}",
    ),
    ("env GH_TOKEN= API_KEY={value} {run}", "env GH_TOKEN= API_KEY={mask} {run}"),
    ("make --token test{value} lint; {run}", "make --token {mask} lint; {run}"),
)


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize(("script", "expected"), HIDING_SCRIPTS)
def test_a_script_is_masked_in_its_own_spelling(script: str, expected: str, listed: bool) -> None:
    value = _random_text("value in a script")
    for run, refused in ((FULL_SUITE, True), (TARGETED, False)):
        text, masked = (
            shape.replace("{value}", value).replace("{mask}", REDACTION_MARKER).replace("{run}", run)
            for shape in (script, expected)
        )
        event = _codex_run(command=["bash", "-lc", text] if listed else text)
        assert _commands(event) == [[shlex.join(["bash", "-lc", masked]) if listed else masked]]
        assert (scoped_refusal(event) is not None) is (refused or (listed and "--token test{value}" in script))


TARGETED_BESIDE_A_QUOTED_WORD = (
    f'grep -rn "token=" src; {TARGETED}; echo "done"',
    f'grep "token=" src; {TARGETED} -k "login"',
    f'grep "token=" src; {TARGETED} && git commit -m "login"',
)


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("script", TARGETED_BESIDE_A_QUOTED_WORD)
def test_a_targeted_run_after_a_search_for_a_key_name_keeps_its_test_file(script: str, listed: bool) -> None:
    event = _codex_run(command=["bash", "-lc", script] if listed else script)
    assert TARGETED in _commands(event)[0][0]
    assert scoped_refusal(event) is None


VALUES_BEHIND_ANOTHER_KEY = (
    "API_KEY= DB_PASSWORD='{value}' {run}",
    "API_KEY= DB_PASSWORD='{value} {value}' {run}",
    "API_KEY= password:'{value}' {run}",
    'grep "token=" f; API_KEY="{value}" {run}',
    'grep "token=" f; export API_KEY="{value}"; {run}',
    'API_KEY=("{value}" b)\ncurl -H "Authorization: Bearer {value}" url; {run}',
    'API_KEY=(a "{value} {value}"); curl -H "Authorization: Bearer {value}" url; {run}',
)


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("script", VALUES_BEHIND_ANOTHER_KEY)
def test_a_named_value_is_masked_whatever_the_first_mask_took_as_a_value(script: str, listed: bool) -> None:
    value = _random_text("value behind another key")
    text = script.replace("{value}", value).replace("{run}", TARGETED)
    event = _codex_run(command=["bash", "-lc", text] if listed else text)
    ((command,),) = _commands(event)
    assert value not in command and TARGETED in command
    assert scoped_refusal(event) is None


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize(
    "rest",
    [
        f"git commit -m 'fix; {FULL_SUITE}' # don't push",
        f"ls # don't retry; {FULL_SUITE} is slow",
        f"cat <<'EOF'\nit's text\nEOF\ngit commit -m 'fix; {FULL_SUITE}' # don't push",
    ],
)
def test_an_apostrophe_the_shell_does_not_read_as_a_quote_invents_no_suite_run(rest: str, listed: bool) -> None:
    header = "curl -H 'Authorization: Bearer {}' url; "
    script = f"{header.format(_random_text('value before a comment'))}{rest}"
    masked = f"{header.format(REDACTION_MARKER)}{rest}"
    # why: the first mask of the text takes the closing quote and reads as a suite run, and such a refusal stays.
    first_mask = masked.replace(f"{REDACTION_MARKER}'", REDACTION_MARKER)
    event = _codex_run(command=["bash", "-lc", script] if listed else script)
    assert _commands(event) == [[shlex.join(["bash", "-lc", masked]) if listed else first_mask]]
    assert (scoped_refusal(event) is None) is listed


QUOTED_PARENTHESES = ("N=$(sed 's/)/x/' f)", "n=$(python3 -c 'print(1)')")
HEADER = "curl -H 'Authorization: Bearer {value}' url"


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("start", QUOTED_PARENTHESES)
@pytest.mark.parametrize(
    "rest",
    [
        f"git commit -m 'fix; {FULL_SUITE}'; {HEADER}",
        f"{HEADER}; {TARGETED}",
    ],
)
def test_a_quoted_parenthesis_in_a_substitution_is_no_open_quote(start: str, rest: str, listed: bool) -> None:
    script = f"{start}; {rest}"
    text = script.replace("{value}", _random_text("value after a substitution"))
    masked = script.replace("{value}", REDACTION_MARKER)
    # why: the first mask of the text takes the closing quote and reads as a suite run, and such a refusal stays.
    first_mask = script.replace("{value}'", REDACTION_MARKER)
    event = _codex_run(command=["bash", "-lc", text] if listed else text)
    recorded = _commands(event)[0][0]
    assert (scoped_refusal(event) is None) is (listed or FULL_SUITE not in rest)
    if FULL_SUITE in rest:
        assert recorded == (shlex.join(["bash", "-lc", masked]) if listed else first_mask)


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("start", [*QUOTED_PARENTHESES, "echo 'open"])
def test_a_named_value_is_masked_in_a_text_the_scoped_check_cannot_read(start: str, listed: bool) -> None:
    value = _random_text("value in an unreadable text")
    script = f"API_KEY= DB_PASSWORD='{value} {value}' {TARGETED}; {start}"
    ((command,),) = _commands(_codex_run(command=["bash", "-lc", script] if listed else script))
    assert value not in command and TARGETED in command


READABLE_BESIDE_A_VALUE = (
    'git commit -m "fix token: {value}"; git push origin main; echo "done"',
    'curl "https://host/?token={value}"; git push origin main; echo "done"',
    'curl "https://host/?a=1&token={value}" -o x; git push origin main; echo "done"',
    'python3 -c "f(token=\'{value}\')"; git push origin main; echo "done"',
    "docker run -v $PWD:/work img",
    "docker run -v /tmp/pwd:/work:rw img",
    "echo \"an 'event' key: 'init'\"",
)


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("script", READABLE_BESIDE_A_VALUE)
def test_a_command_beside_a_masked_value_stays_readable(script: str, listed: bool) -> None:
    whole = f"{HEADER}; {script}; {FULL_SUITE}"
    text = whole.replace("{value}", _random_text("value in a quoted word"))
    masked = whole.replace("{value}", REDACTION_MARKER)
    event = _codex_run(command=["bash", "-lc", text] if listed else text)
    assert _commands(event) == [[shlex.join(["bash", "-lc", masked]) if listed else masked]]


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("words", ["docker run -v $PWD:/work img", "ls -v /tmp/pwd:/work:rw"])
def test_a_bind_mount_is_no_named_value(words: str, listed: bool) -> None:
    command = words.split() if listed else words
    assert _commands(_codex_run(command=command)) == [[shlex.join(command) if listed else words]]


@pytest.mark.parametrize("script", ["\"API_KEY=\"'{value} {value}'", "x '; API_KEY='{value} {value}'"])
def test_a_value_joined_to_an_enclosing_quote_is_masked_whole(script: str) -> None:
    value = _random_text("value joined to a quote")
    ((command,),) = _commands(_codex_run(command=f'API_KEY= {script.replace("{value}", value)}; {HARMLESS} "x"'))
    assert value not in command


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("before", ["", f"{HEADER}; ", 'grep "token=" src; '])
@pytest.mark.parametrize("parameter", ["ghp_{value}", "https://user:{value}@host/", "Bearer {value}"])
def test_a_credential_in_a_test_id_is_masked_and_the_run_stays_targeted(
    parameter: str, before: str, listed: bool
) -> None:
    value = _random_text("value in a test id")
    script = f'{before}uv run pytest "tests/test_app.py::test_x[{parameter}]"; echo "done"'.replace("{value}", value)
    event = _codex_run(command=["bash", "-lc", script] if listed else script)
    ((command,),) = _commands(event)
    assert value not in command and "tests/test_app.py::" in command
    assert scoped_refusal(event) is None


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
def test_a_removed_test_guard_stays_refused_beside_a_suite_run_and_a_guard_record(listed: bool) -> None:
    script = f"export API_KEY=;unset PYTEST_PLUGINS; {FULL_SUITE}"
    event = _codex_run(command=["bash", "-lc", script] if listed else script)
    turn = TurnResult(0, tool_calls=recorded_calls(event))
    reason = full_suite_refusal([turn], [{"event": "allowed", "files": []}])
    if listed:
        assert reason is not None and reason.startswith(f"{SCOPED_REVIEW} {REMOVED_GUARD}: ")
    else:
        # why: the first mask of the text takes the removal with the value, so only the suite run is left to refuse.
        assert reason is None and str(scoped_refusal(event)).startswith(f"{REFUSAL}: ")


@pytest.mark.parametrize("last", ["tests/test_app.py", "-k"])
def test_a_word_that_narrows_a_run_is_no_value_of_an_empty_assignment(last: str) -> None:
    words = [*TARGETED.split()[:3], "API_KEY=", last, "login"]
    assert last in _commands(_codex_run(command=words))[0][0].split()
    assert scoped_refusal(_codex_run(command=words)) is None


@pytest.mark.parametrize("listed", [False, True], ids=["text", "list"])
@pytest.mark.parametrize("start", ['curl --token "{value} url', "curl --token '{value}\nAPI_KEY={value}"])
def test_a_value_behind_a_quote_that_never_closes_is_masked(start: str, listed: bool) -> None:
    value = _random_text("value behind an open quote")
    for separator in (";", "; ", "\n"):
        script = f"{start.replace('{value}', value)}{separator}{FULL_SUITE}"
        assert value not in str(_commands(_codex_run(command=["bash", "-lc", script] if listed else script)))


@pytest.mark.parametrize("assignment", ["GH_TOKEN=", "AUTH_KIND=bearer"])
def test_a_shell_after_an_assignment_is_recorded_with_its_script(assignment: str) -> None:
    words = ["env", assignment, "bash", "-lc", FULL_SUITE]
    assert _commands(_codex_run(command=words)) == [[f"env {assignment} bash -lc '{FULL_SUITE}'"]]


def test_a_very_long_script_of_a_list_is_judged_and_recorded_like_its_text() -> None:
    value = _random_text("value beside a long script")
    script = f"{FULL_SUITE}; echo {'a ' * 60_000}"
    words = ["bash", "-lc", script, "password:", value]
    ((command,),) = _commands(_codex_run(command=words))
    assert command.startswith(f"bash -lc '{FULL_SUITE}; echo a a")
    assert command.endswith(f"password: '{REDACTION_MARKER}'")
    reason = scoped_refusal(_codex_run(command=words))
    assert reason is not None and reason.startswith(f"{REFUSAL}: ")


@pytest.mark.parametrize("rest", ["\\ tail", '\\"tail', "\\'tail"])
@pytest.mark.parametrize("flag", ["--token ", "--token=", "--password=", "--api-key "])
def test_a_value_with_an_escaped_space_or_quote_is_masked_in_a_list_as_in_text(flag: str, rest: str) -> None:
    value = _random_text("escaped value")
    script = f"curl {flag}{value}{rest} url"
    masked = f"curl {flag}{REDACTION_MARKER} url"
    assert _commands(_codex_run(command=script)) == [[masked]]
    assert _commands(_codex_run(command=["bash", "-lc", script])) == [[f"bash -lc '{masked}'"]]


def test_a_masked_header_keeps_the_closing_quote_of_its_script() -> None:
    script = f"{FULL_SUITE}; curl -H Authorization:Bearer {_random_text('header')}"
    ((command,),) = _commands(_codex_run(command=["bash", "-lc", script]))
    assert command == f"bash -lc '{FULL_SUITE}; curl -H Authorization:Bearer {REDACTION_MARKER}'"


@pytest.mark.parametrize(
    "run",
    [_claude_run, lambda **arguments: _codex_run(arguments=json.dumps(arguments)), _agy_run, _generic_run],
)
def test_a_key_name_that_carries_a_credential_never_reaches_the_written_row(run: Runner, tmp_path: Path) -> None:
    token, value = f"ghp_{_random_text('key name')}", _random_text("assignment")
    names = (token, f"API_KEY={value}", f"curl --token {value} url", f"--api-key '{value} b'")
    event = run(command=HARMLESS, api_key="x", **dict.fromkeys(names, "x"))
    record_turn_observability(TurnConfig(cwd=str(tmp_path)), TurnResult(0), json.dumps(event), "2026-12-25T00:00:00Z")
    written = default_observability_log_path(tmp_path).read_text(encoding="utf-8")
    assert token not in written and value not in written
    (call,) = json.loads(written)["tool_calls"]
    masked = [name.format(REDACTION_MARKER) for name in ("{}", "API_KEY={}", "curl --token {} url", "--api-key {}")]
    assert call["argument_keys"] == sorted([*masked, "api_key", "command"])


def test_a_call_with_one_command_keeps_the_known_row_shape() -> None:
    event = _update(tool_name="run_command", command=TARGETED, tool_info={"parameters": {"CommandLine": TARGETED}})
    (call,) = recorded_calls(event)
    assert set(call) == ONE_COMMAND_KEYS


def test_every_command_of_a_call_is_recorded_and_only_test_commands_make_test_runs() -> None:
    parameters = {"command": HARMLESS, "cmd": FULL_SUITE, "CommandLine": TARGETED}
    event = _update(tool_name="run_command", duration_seconds=2.0, tool_info={"parameters": parameters})
    record = build_turn_record(TurnConfig(), TurnResult(0), json.dumps(event), "2026-12-25T00:00:00Z")
    (call,) = record["tool_calls"]
    assert (call["command"], call["further_commands"]) == (HARMLESS, [FULL_SUITE, TARGETED])
    assert call["kind"] == "test_run"
    rows = [(row["command"], row["duration_seconds"], row["scope"]) for row in record["test_runs"]]
    assert rows == [(FULL_SUITE, 2.0, "full_suite"), (TARGETED, NOT_MEASURED, "targeted")]


FIRST = _update(tool_name="run_command", tool_info={"parameters": {"CommandLine": FULL_SUITE}})


@pytest.mark.parametrize(
    ("later", "expected"),
    [
        ({"tool_name": "view_file"}, [[FULL_SUITE], [""]]),
        ({"tool_name": "run_command", "input": {"script": "x"}}, [[FULL_SUITE], [""]]),
        ({"tool_name": "run_command", "input": "{broken"}, [[FULL_SUITE], [""]]),
        ({"tool_name": "run_command", "input": ["x"]}, [[FULL_SUITE], [""]]),
        ({"tool_name": "run_command", "Path": "src/app.py"}, [[FULL_SUITE], [""]]),
        ({"tool_name": "run_command", "command": HARMLESS}, [[FULL_SUITE], [HARMLESS]]),
        ({"tool_name": "run_command", "command": FULL_SUITE}, [[FULL_SUITE]]),
        ({"tool_name": "run_command", "command": HARMLESS, "cmd": FULL_SUITE}, [[HARMLESS, FULL_SUITE]]),
        ({"tool_name": "run_command", "input": {"conversation_id": "c"}, "duration_seconds": 1.5}, [[FULL_SUITE]]),
        ({"tool_name": "run_command", "conversation_id": "c", "input": "{ }"}, [[FULL_SUITE]]),
        *(({"input": empty}, [[FULL_SUITE]]) for empty in ([], {}, None, "[]", "[ ]", "null", '""', " ")),
        *(({"input": filled}, [[FULL_SUITE], [""]]) for filled in ([""], 0, '["x"]', "[broken", "text")),
        ({"command": [], "paths": [], "Path": []}, [[FULL_SUITE]]),
        ({"duration_seconds": 1.5}, [[FULL_SUITE]]),
        ({"command": HARMLESS}, [[FULL_SUITE], [HARMLESS]]),
    ],
)
def test_a_later_update_of_a_step_never_hides_an_earlier_command(
    later: dict[str, Any], expected: list[list[str]]
) -> None:
    assert _commands(FIRST, _update(**later)) == expected


def test_a_closing_update_takes_over_every_command_and_its_own_duration() -> None:
    both = _update(tool_name="run_command", command=HARMLESS, cmd=FULL_SUITE)
    (call,) = recorded_calls(both, _update(tool_name="run_command", duration_seconds=1.5))
    assert (call["command"], call["further_commands"]) == (HARMLESS, [FULL_SUITE])
    assert (call["duration_seconds"], call["kind"]) == (1.5, "test_run")


def test_calls_split_from_one_step_do_not_move_the_key_of_a_step_without_an_index() -> None:
    nameless = {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command", "cmd": "ls"}}
    assert _commands(FIRST, _update(command=HARMLESS), nameless) == [[FULL_SUITE], [HARMLESS], ["ls"]]


PLACED_PAIRS = (
    lambda one, other: _update(tool_name="run_command", command=one, input={"command": other}),
    lambda one, other: _update(tool_name="run_command", input={"command": one}, arguments={"command": other}),
    lambda one, other: _update(tool_info={"name": "run_command", "command": one, "parameters": {"command": other}}),
    lambda one, other: _update(function={"name": "run_command", "command": one, "arguments": {"command": other}}),
    lambda one, other: _update(tool_info={"parameters": {"command": one}}, function={"arguments": {"command": other}}),
    lambda one, other: _update(tool_name="run_command", input={"command": one, "CommandLine": other}),
)


@pytest.mark.parametrize("place", PLACED_PAIRS)
@pytest.mark.parametrize("harmless", [HARMLESS, "echo 'open", "cat <<EOF"])
def test_a_suite_run_beside_another_command_is_refused_in_either_order(
    place: Callable[[str, str], dict[str, Any]], harmless: str
) -> None:
    assert scoped_refusal(place(harmless, FULL_SUITE)) == f"{REFUSAL}: {FULL_SUITE}"
    assert scoped_refusal(place(FULL_SUITE, harmless)) == f"{REFUSAL}: {FULL_SUITE}"
    assert scoped_refusal(place(FULL_SUITE, FULL_SUITE)) == f"{REFUSAL}: {FULL_SUITE}"
    assert scoped_refusal(place(harmless, TARGETED)) is None


@RUNNERS
def test_a_list_command_is_judged_like_its_text(run: Runner) -> None:
    value = _random_text("judged flag value")
    for words in (
        ["uv", "run", "task", "test"],
        ["bash", "-lc", FULL_SUITE],
        ["uv", "run", "task", "test", f"--token={value} b"],
        ["uv", "run", "task", "test", "--token", f"{value} b"],
        ["bash", "-lc", f"{FULL_SUITE} --token={value}"],
        ["bash", "-lc", f"{FULL_SUITE}; curl -H Authorization:Bearer {value}"],
    ):
        reason = scoped_refusal(run(command=words))
        assert reason is not None and reason.startswith(f"{REFUSAL}: "), words
        assert value not in reason
    assert scoped_refusal(run(command=["grep", FULL_SUITE])) is None


@RUNNERS
@pytest.mark.parametrize("shell", [["bash", "-lc"], ["env", "A=1", "sh", "-c"]], ids=["shell", "launched-shell"])
@pytest.mark.parametrize("opening", ["<<EOF", '<<"EOF"', "<<'EOF'", "<<-EOF", "<< EOF"])
def test_a_here_document_in_a_list_script_hides_no_suite_run(run: Runner, shell: list[str], opening: str) -> None:
    document = f"cat {opening}\nhi\nEOF"
    for script in (f"{FULL_SUITE}\n{document}", f"{document}\n{FULL_SUITE}"):
        reason = scoped_refusal(run(command=[*shell, script]))
        assert reason is not None and reason.startswith(f"{REFUSAL}: ") and "more)" not in reason
    for script in (f"{TARGETED}\n{document}", f"cat {opening}\n{FULL_SUITE}\nEOF\n{TARGETED}"):
        assert scoped_refusal(run(command=[*shell, script])) is None


@pytest.mark.parametrize(
    ("script", "refused"),
    [
        (f"{FULL_SUITE}\n{{document}}\nmake lint", True),
        (f"bash -c '{{document}}\n{FULL_SUITE}'", True),
        (f"bash -c '{FULL_SUITE}; {{document}}'", True),
        (f"{FULL_SUITE}; bash -c '{{document}}'", True),
        (f"{FULL_SUITE}; sh -c task; {{document}}", True),
        (f"env A=1 sh -c '{{document}}\n{FULL_SUITE}'", True),
        (f"bash -c 'cat <<X\nit is\nX\nsh -c \"{{document}}\n{FULL_SUITE}\"'", True),
        (f"bash -c '{{document}}\n{TARGETED}'", False),
        (f"cat <<X\nbash -c '{FULL_SUITE}'\nX\nbash -c '{{document}}'", False),
        (f"git commit -m 'fix; {FULL_SUITE}'; bash -c '{{document}}'", False),
    ],
)
def test_a_here_document_in_a_script_neither_hides_nor_repeats_a_run_beside_it(script: str, refused: bool) -> None:
    document = "cat <<EOF\nhi\nEOF"
    reason = scoped_refusal(_codex_run(command=["bash", "-lc", script.replace("{document}", document)]))
    assert (reason is not None) is refused
    assert reason is None or (reason.startswith(f"{REFUSAL}: ") and "more)" not in reason)


def test_two_suite_runs_in_one_recorded_script_are_reported_as_one_command() -> None:
    script = f"{FULL_SUITE}\ncat <<EOF\nhi\nEOF\n{FULL_SUITE}"
    reason = scoped_refusal(_codex_run(command=["bash", "-lc", script]))
    assert reason is not None and "more)" not in reason


def test_a_script_flag_of_a_later_command_in_a_text_is_no_script() -> None:
    assert scoped_refusal(_codex_run(command=f"bash build.sh && grep -c '{FULL_SUITE}' log")) is None


def test_a_suite_run_behind_a_here_document_is_logged_as_a_full_suite_run(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=logger.name)
    calls = recorded_calls(_codex_run(command=["bash", "-lc", f"cat <<EOF\nhi\nEOF\n{FULL_SUITE}"]))
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=calls)])
    assert "test_run (full_suite) not measured: " in caplog.messages[-1]


@pytest.mark.parametrize(
    "later",
    [
        {"tool_name": "run_command", "command": HARMLESS},
        {"tool_name": "view_file", "Path": "src/app.py"},
        {"tool_name": "run_command", "input": {"script": "x"}},
        {"tool_name": "run_command", "input": {"conversation_id": "c"}},
    ],
)
def test_a_suite_run_an_earlier_update_reported_is_still_refused(later: dict[str, Any]) -> None:
    assert scoped_refusal(FIRST, _update(**later)) == f"{REFUSAL}: {FULL_SUITE}"


def test_an_unreadable_update_after_a_readable_command_is_refused_as_not_measured() -> None:
    readable = _update(tool_name="run_command", command=HARMLESS)
    reason = scoped_refusal(readable, _update(tool_name="run_command", input={"script": "x"}))
    assert reason is not None and reason.startswith(UNMEASURED_REFUSAL)


@RUNNERS
@pytest.mark.parametrize(
    ("prefix", "masked"), [("ghp_", REDACTION_MARKER), ("API_KEY=", f"API_KEY={REDACTION_MARKER}")]
)
def test_a_key_name_with_a_credential_reaches_neither_the_refusal_nor_the_turn_lines(
    run: Runner, prefix: str, masked: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=logger.name)
    value = _random_text("refused key name")
    event = run(**{f"{prefix}{value}": "x", "api_key": "x"})
    reason = scoped_refusal(event)
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=recorded_calls(event))])
    assert reason is not None and f"argument keys: {masked}, api_key" in reason
    assert len(caplog.messages) == 2 and value not in f"{reason} {caplog.text}"


def test_every_command_of_a_call_is_logged_and_any_suite_run_sets_the_label(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=logger.name)
    calls = recorded_calls(_update(tool_name="run_command", command=FULL_SUITE, cmd=TARGETED))
    log_scoped_turns("iter-1/reviewer-1", [TurnResult(0, tool_calls=calls)])
    assert caplog.messages[-1].endswith(f"test_run (full_suite) not measured: {FULL_SUITE}; {TARGETED}")
