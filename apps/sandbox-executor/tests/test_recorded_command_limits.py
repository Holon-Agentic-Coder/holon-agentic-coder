from __future__ import annotations

import json
import logging
import re
import shlex
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from sandbox_executor.agy_tool_arguments import refusal_reason
from sandbox_executor.flow_observability import (
    DEFAULT_LOG_RELPATH,
    read_observability_rows,
    record_turn_observability,
)
from sandbox_executor.recorded_command_text import MAX_TWICE_MASKED_LENGTH, _masked_text
from sandbox_executor.redaction import REDACTION_MARKER, redact_command_args
from sandbox_executor.review_scoped_guard import GUARD_VARIABLE, PLAIN_FULL_SUITE_SEEN, judge_scoped_turn
from sandbox_executor.review_turn_trace import full_suite_refusal, log_scoped_turns, scoped_commands
from sandbox_executor.turns import TurnConfig, TurnResult

from tests import seeded_secrets
from tests.review_scoped_fixtures import agy_event, codex_event, random_text, recorded_calls, scoped_refusal

SUITE_REFUSAL = "scoped review ran the full test suite"
GUARD_REFUSAL = "scoped review removed the test guard"
FULL_SUITE = "uv run task test"
CHECK_FIELD = "unmasked_check"
GUARD_RECORD = ({"event": "allowed", "files": []},)
# why: processor time is measured, because other test processes on a busy machine stretch the time on the clock.
RECORDING_SECONDS = 2.0


def _recorded(command: str | list[str]) -> str:
    (call,) = recorded_calls(codex_event(command=command))
    return call["command"]


def _repeated(start: str, repeated: str, length: int) -> str:
    return start + repeated * -(-(length - len(start)) // len(repeated))


LONG_COMMANDS = {
    "one-run-of-many-files": _repeated("uv run pytest ", "tests/unit/test_module_file.py ", 101_000),
    "many-runs-with-values": _repeated(
        "", "uv run pytest tests/test_app.py --auth-token abc; API_KEY=x uv run task lint;\n", 97_000
    ),
}
COMMAND_FORMS = {"text": str, "words": str.split, "script": lambda text: ["bash", "-lc", text]}


@pytest.mark.parametrize("form", COMMAND_FORMS)
@pytest.mark.parametrize("name", LONG_COMMANDS)
def test_a_long_command_is_recorded_without_a_long_wait(name: str, form: str) -> None:
    event = codex_event(command=COMMAND_FORMS[form](LONG_COMMANDS[name]))
    started = time.process_time()
    (call,) = recorded_calls(event)
    assert time.process_time() - started < RECORDING_SECONDS
    assert call["command"].count("uv run pytest ") >= 1
    assert "abc" not in call["command"] and "API_KEY=x" not in call["command"]
    assert scoped_refusal(event) is None


SEARCH_RUN_AND_PROSE = "grep -rn 'API_KEY=' src | uv run pytest tests/test_app.py -k 'token: x'; echo done\n"
JUST_BELOW_THE_LIMIT = SEARCH_RUN_AND_PROSE * (MAX_TWICE_MASKED_LENGTH // len(SEARCH_RUN_AND_PROSE))


@pytest.mark.parametrize("form", COMMAND_FORMS)
def test_a_text_full_of_masks_that_change_its_reading_is_recorded_without_a_long_wait(form: str) -> None:
    event = codex_event(command=COMMAND_FORMS[form](JUST_BELOW_THE_LIMIT))
    started = time.process_time()
    (call,) = recorded_calls(event)
    assert time.process_time() - started < RECORDING_SECONDS
    assert "token: x" not in call["command"] and call["command"].count("echo done") >= 1
    assert scoped_refusal(event) is None


def test_a_run_is_masked_only_when_a_look_at_every_part_would_take_too_long() -> None:
    line = "grep -rn 'API_KEY=' ******* | uv run pytest tests/test_app.py -k 'token: *******'; echo done\n"
    assert _recorded(SEARCH_RUN_AND_PROSE) == line
    recorded = _recorded(JUST_BELOW_THE_LIMIT)
    masked_line = "grep -rn 'API_KEY=' ******* | ******* ******* ******* ******* ******* 'token: *******'; echo done\n"
    assert set(recorded.splitlines(keepends=True)) <= {line, masked_line}
    assert masked_line in recorded and recorded.count("\n") == JUST_BELOW_THE_LIMIT.count("\n")


MANY_PARTS_LENGTHS = [2_200, 20_000, MAX_TWICE_MASKED_LENGTH - 200]
LAST_COMMANDS = [
    (f"GH_TOKEN= {FULL_SUITE}", SUITE_REFUSAL),
    (f"cat <<EOF\nhi\nEOF\nGH_TOKEN= {FULL_SUITE}", SUITE_REFUSAL),
    (f"env -i {FULL_SUITE}", GUARD_REFUSAL),
    (f"unset {GUARD_VARIABLE}", GUARD_REFUSAL),
    ("GH_TOKEN= uv run pytest tests/test_app.py", None),
]


@pytest.mark.parametrize("form", ["text", "script"])
@pytest.mark.parametrize("length", MANY_PARTS_LENGTHS)
@pytest.mark.parametrize(("last", "refusal"), LAST_COMMANDS)
def test_a_long_text_keeps_each_value_masked_and_each_refusal(
    last: str, refusal: str | None, length: int, form: str
) -> None:
    value = random_text("value the first mask misses in a long text")
    start = SEARCH_RUN_AND_PROSE * (length // len(SEARCH_RUN_AND_PROSE))
    text = f'{start}bash -c "DB_PASSWORD=\\"x {value}\\" ls"\n{last}'
    event = codex_event(command=COMMAND_FORMS[form](text))
    (call,) = recorded_calls(event)
    assert value not in call["command"] and "token: x" not in call["command"]
    reason = scoped_refusal(event)
    assert reason is None if refusal is None else str(reason).startswith(f"{refusal}: ")


@pytest.mark.parametrize("length", MANY_PARTS_LENGTHS)
def test_a_run_behind_many_settings_that_end_in_a_colon_is_refused(length: int) -> None:
    setting = "PYTHONPATH=/src/auth: "
    command = f"{setting * (length // len(setting))}{FULL_SUITE}"
    assert _recorded(command) == command
    assert str(scoped_refusal(codex_event(command=command))).startswith(f"{SUITE_REFUSAL}: ")


@pytest.mark.parametrize("form", COMMAND_FORMS)
@pytest.mark.parametrize("unit", ["token:", "token=", "token:,", "token:/", "token: "])
def test_a_long_run_of_keys_is_recorded_without_a_long_wait(unit: str, form: str) -> None:
    value = random_text("value behind a long run of keys")
    keys = unit * ((MAX_TWICE_MASKED_LENGTH - 100) // len(unit))
    event = codex_event(command=COMMAND_FORMS[form](f"{keys} API_KEY={value}"))
    started = time.process_time()
    (call,) = recorded_calls(event)
    assert time.process_time() - started < RECORDING_SECONDS
    assert value not in call["command"]


MANY_KEPT_PARTS = {
    "empty-assignments": ("GH_TOKEN= ", FULL_SUITE, True),
    "empty-assignments-before-a-target": ("GH_TOKEN= ", "uv run pytest tests/test_app.py", False),
    "runs": (f"GH_TOKEN= {FULL_SUITE}; ", "ls", True),
    "lines-of-runs": ("GH_TOKEN= make test\n", "ls", True),
    "assigned-assignments": ("GH_TOKEN= K=11 ", FULL_SUITE, True),
    "searches-and-prose": (SEARCH_RUN_AND_PROSE, f"GH_TOKEN= {FULL_SUITE}", True),
    "values-with-a-dash": ("GH_TOKEN= -K=11 ls; ", FULL_SUITE, True),
    "values-with-an-escaped-dash": ("GH_TOKEN= \\-K=11 ls; ", FULL_SUITE, True),
}


@pytest.mark.parametrize("form", ["text", "script"])
@pytest.mark.parametrize("length", [5_000, 25_000, MAX_TWICE_MASKED_LENGTH - 100])
@pytest.mark.parametrize("name", MANY_KEPT_PARTS)
def test_a_run_among_thousands_of_parts_is_judged_without_a_long_wait(name: str, length: int, form: str) -> None:
    unit, last, is_refused = MANY_KEPT_PARTS[name]
    event = codex_event(command=COMMAND_FORMS[form](unit * (length // len(unit)) + last))
    started = time.process_time()
    (call,) = recorded_calls(event)
    assert time.process_time() - started < RECORDING_SECONDS
    assert "K=11" not in call["command"] and "token: x" not in call["command"]
    assert str(scoped_refusal(event)).startswith(f"{SUITE_REFUSAL}: ") is is_refused


JUDGED_TEXTS = [
    [],
    ["ls", f"echo {FULL_SUITE}"],
    [f"uv run pytest tests/test_app.py; {FULL_SUITE}"],
    ["python -m pytest", "uv run pytest -k x"],
    ["make test", f"bash -c 'env -i {FULL_SUITE}'"],
    [f"unset {GUARD_VARIABLE}", "make test"],
    [f"echo {GUARD_VARIABLE}=1 | sh"],
]


@pytest.mark.parametrize("texts", JUDGED_TEXTS)
def test_the_remembered_judgement_is_that_of_the_scoped_check(texts: list[str]) -> None:
    for _ in range(2):
        assert refusal_reason(texts) == judge_scoped_turn(texts, ()).reason


@pytest.mark.parametrize(("option", "is_refused"), [("-v", True), ("-kfoo", False)])
def test_a_selection_setting_among_thousands_of_parts_keeps_the_judgement(option: str, is_refused: bool) -> None:
    settings = "GH_TOKEN= K=11 " * 1_000
    event = codex_event(command=f"{settings}GH_TOKEN= PYTEST_ADDOPTS={option} GH_TOKEN= K=11 uv run pytest")
    (call,) = recorded_calls(event)
    assert "K=11" not in call["command"] and call["command"].endswith(" uv run pytest")
    assert str(scoped_refusal(event)).startswith(f"{SUITE_REFUSAL}: ") is is_refused


@pytest.mark.parametrize("held", ["{{{value}}}", "[{value}]", ",{value}"])
@pytest.mark.parametrize("keys", ["auth=token=", "auth=token:", "password=x,api_key="])
def test_a_value_behind_a_key_that_the_first_mask_took_is_masked(keys: str, held: str) -> None:
    value = random_text("value behind a key taken as a value")
    text = f"curl -d {keys}{held.format(value=value)} u"
    masked = f"curl -d {keys.partition('=')[0]}={REDACTION_MARKER} u"
    assert _recorded(text) == masked
    assert value not in _recorded(text.split()) and value not in _recorded(["bash", "-lc", text])


def test_a_key_inside_the_value_of_a_key_ends_with_that_value() -> None:
    value = random_text("value behind joined keys")
    assert _recorded(f"ls token:token:{value} password=token={value} x") == "ls token:******* password=******* x"
    command = f"PYTHONPATH=/src/auth: API_KEY={value} {FULL_SUITE}"
    assert _recorded(command) == f"PYTHONPATH=/src/auth: API_KEY={REDACTION_MARKER} {FULL_SUITE}"


QUOTED_WORDS = {
    "repeated": ["don't", '"a', "b'"] * 14_500,
    "distinct": [f"docs/unit/module_{number}'s" for number in range(4_300)],
    "claimed": ["apps/bearer", "ls"] * 3_800,
    "assigned": ["API_KEY=a b"] * 9_300,
}


@pytest.mark.parametrize("name", QUOTED_WORDS)
def test_a_long_list_of_quotes_or_keys_is_recorded_without_a_long_wait(name: str) -> None:
    words = QUOTED_WORDS[name]
    started = time.process_time()
    recorded = _recorded(words)
    assert time.process_time() - started < RECORDING_SECONDS
    assert len(shlex.split(recorded)) == len(words)


@pytest.mark.parametrize("length", [100, MAX_TWICE_MASKED_LENGTH + 1])
def test_a_value_whose_quote_closes_in_a_later_word_is_masked_in_a_list_of_any_length(length: int) -> None:
    value = random_text("quoted value over two words")
    words = ["curl", "API_KEY='x", f"{value}'", "it's", "https://x", "a" * length]
    assert _recorded(words) == shlex.join(["curl", f"API_KEY='{REDACTION_MARKER}'", REDACTION_MARKER, *words[3:]])


@pytest.mark.parametrize(("excess", "masked_twice"), [(0, True), (1, False)])
def test_a_text_above_the_limit_is_masked_once(excess: int, masked_twice: bool) -> None:
    start = "GH_TOKEN= uv run pytest tests/test_app.py; echo "
    padding = "a" * (MAX_TWICE_MASKED_LENGTH - len(start) + excess)
    program = "uv" if masked_twice else REDACTION_MARKER
    assert _recorded(f"{start}{padding}") == f"GH_TOKEN= {program} run pytest tests/test_app.py; echo {padding}"


@pytest.mark.parametrize(("excess", "masked_twice"), [(0, True), (1, False)])
def test_a_list_above_the_limit_keeps_all_its_words(excess: int, masked_twice: bool) -> None:
    value = random_text("flag value in a long list")
    words = ["env", "GH_TOKEN=", "uv", "run", "pytest", "tests/test_app.py", "--token", value]
    padding = "a" * (MAX_TWICE_MASKED_LENGTH - sum(map(len, words)) + excess)
    program = "uv" if masked_twice else REDACTION_MARKER
    masked = ["env", "GH_TOKEN=", program, *words[3:-1], REDACTION_MARKER, padding]
    assert _recorded([*words, padding]) == shlex.join(masked)


def test_a_value_with_a_space_is_masked_whole_in_a_long_list() -> None:
    value = random_text("assigned value in a long list")
    words = ["env", f"DB_PASSWORD={value} {value}", "ls", "a" * MAX_TWICE_MASKED_LENGTH]
    assert _recorded(words) == shlex.join(["env", f"DB_PASSWORD={REDACTION_MARKER}", *words[2:]])


# why: the expected texts were recorded with the code before the second mask existed.
REFUSED_FIRST_MASKS = [
    (
        'bash -lc "curl --token \\"it\'s\\" u; uv run task test"',
        'bash -lc "curl --token ******* u; uv run task test"',
    ),
    (
        "echo don't\nexport API_KEY=\"Alpha'Beta\" # don't\nmake test",
        "echo don't\nexport API_KEY=\"*******\" # don't\nmake test",
    ),
    (
        'bash -lc "git commit -m \\"don\'t\\" && echo \\"password: Alpha\\" || npm test'
        ' || docker run --env=DB_PASSWORD=\\"Alpha Beta\\" img"',
        'bash -lc "git commit -m \\"don\'t\\" && echo \\"password: *******" || npm test'
        ' || docker run --env=DB_PASSWORD=*******"Alpha Beta\\" img"',
    ),
]


@pytest.mark.parametrize(("command", "first_mask"), REFUSED_FIRST_MASKS)
def test_a_refusal_of_the_first_mask_is_never_lost(command: str, first_mask: str) -> None:
    assert _recorded(command) == first_mask
    assert str(scoped_refusal(codex_event(command=command))).startswith(f"{SUITE_REFUSAL}: ")


def test_a_command_whose_first_mask_is_accepted_stays_accepted() -> None:
    value = random_text("value beside an accepted run")
    command = f"curl -H 'Authorization: Bearer {value}' url; uv run pytest tests/test_app.py"
    assert value not in _recorded(command)
    assert scoped_refusal(codex_event(command=command)) is None


DOCUMENT = "cat <<EOF\nhi\nEOF"
TARGETED = "uv run pytest tests/test_app.py"
OPEN_QUOTE_SCRIPTS = [
    (f'{FULL_SUITE}\n{DOCUMENT}\ncurl -H "Authorization: Bearer {{value}}" url', SUITE_REFUSAL),
    (f"make test\n{DOCUMENT}\ncurl -H 'Authorization: Bearer {{value}}' url", SUITE_REFUSAL),
    (f'unset {GUARD_VARIABLE}\n{TARGETED}\n{DOCUMENT}\ncurl -H "Authorization: Bearer {{value}}" url', GUARD_REFUSAL),
]


@pytest.mark.parametrize(("script", "refusal"), OPEN_QUOTE_SCRIPTS)
def test_a_here_document_hides_no_refusal_when_the_mask_took_a_closing_quote(script: str, refusal: str) -> None:
    value = random_text("value in a script with a here-document")
    command = shlex.join(["bash", "-lc", script.format(value=value)])
    assert value not in _recorded(command)
    assert str(scoped_refusal(codex_event(command=command))).startswith(f"{refusal}: ")


CREDENTIAL_ARGUMENTS = [
    "-H Authorization: Bearer -k{value}",
    "-H Authorization:Bearer -k{value}",
    "-H Authorization: Bearer tests/test_{value}.py",
    "Bearer -k{value}",
    "bearer -k{value}",
    "tests/ghp_{value}/test_app.py",
    "tests/test_ghp_{value}.py",
    "password:\n-k{value}",
    "password:\nBearer -k{value}",
    "password:\nbearer -k{value}",
    "password:\nBearer tests/test_{value}.py",
    "password:\napi_key:\n-k{value}",
    "password:\napi_key:\ntests/test_{value}.py",
    "password: -k{value}",
]


@pytest.mark.parametrize("form", COMMAND_FORMS)
@pytest.mark.parametrize("argument", CREDENTIAL_ARGUMENTS)
def test_a_credential_that_reads_like_a_test_argument_is_masked(argument: str, form: str) -> None:
    value = random_text("credential among test arguments")
    event = codex_event(command=COMMAND_FORMS[form](f"{TARGETED} {argument.format(value=value)}"))
    (call,) = recorded_calls(event)
    assert value not in call["command"] and call["command"].count(TARGETED) == 1
    assert scoped_refusal(event) is None


@pytest.mark.parametrize("run", ["make test", FULL_SUITE])
def test_a_run_on_the_line_after_a_key_or_a_scheme_name_stays_readable(run: str) -> None:
    for command in (f"echo password:\n{run}", f"grep -rn Bearer\n{run}"):
        assert _recorded(command) == command


@pytest.mark.parametrize("argument", ["-k{value}", "tests/test_ghp_{value}.py", "tests/ghp_{value}/test_app.py"])
def test_the_mask_of_the_only_selection_of_a_run_invents_no_refusal(argument: str) -> None:
    value = random_text("credential as the only selection")
    header = f"curl -H 'Authorization: Bearer {value}' url"
    command = f"{header}; uv run pytest Authorization: Bearer {argument.format(value=value)}"
    assert value not in _recorded(command)
    assert scoped_refusal(codex_event(command=command)) is None


@pytest.mark.parametrize(
    "command",
    [
        'bash -lc "DB_PASSWORD=\\"x {value}\\" ls; uv run pytest tests/test_ghp_{other}.py"',
        'bash -lc "DB_PASSWORD=\\"x,{value}\\" ls; uv run pytest tests/test_ghp_{other}.py"',
        'bash -lc "API_KEY=\\"x {value}\\" uv run pytest Authorization: Bearer -k{other}"',
    ],
)
def test_a_value_that_the_first_mask_misses_stays_masked_beside_the_only_selection(command: str) -> None:
    value, other = random_text("value the first mask misses"), random_text("credential as the only selection")
    text = command.format(value=value, other=other)
    recorded = _recorded(text)
    assert value not in recorded and other not in recorded
    assert scoped_refusal(codex_event(command=text)) is None


SCRIPT_VALUES = ["{value}", "x {value}", "x -k{value}", "x tests/test_{value}.py"]
SCRIPT_REFUSALS = [
    (f"; {FULL_SUITE}", SUITE_REFUSAL),
    (f" && {FULL_SUITE}", SUITE_REFUSAL),
    ("\nmake test", SUITE_REFUSAL),
    (f" && env -i {FULL_SUITE}", GUARD_REFUSAL),
    (f"; unset {GUARD_VARIABLE}; {TARGETED}", GUARD_REFUSAL),
    (f"; {TARGETED}", None),
    (f" && {TARGETED}", None),
]


@pytest.mark.parametrize("start", ["API_KEY=", "export API_KEY="])
@pytest.mark.parametrize("held", SCRIPT_VALUES)
@pytest.mark.parametrize(("rest", "refusal"), SCRIPT_REFUSALS)
def test_a_quoted_value_in_a_script_text_hides_no_command_after_it(
    rest: str, refusal: str | None, held: str, start: str
) -> None:
    value = random_text("quoted value in a script text")
    command = shlex.join(["bash", "-lc", f"{start}'{held.format(value=value)}'{rest}"])
    recorded, reason = _recorded(command), scoped_refusal(codex_event(command=command))
    assert value not in recorded and recorded.endswith(f"{rest}'")
    assert reason is None if refusal is None else str(reason).startswith(f"{refusal}: ")


@pytest.mark.parametrize("held", ["-k{value}", "tests/test_{value}.py"])
def test_a_credential_behind_the_quotes_of_a_script_text_is_masked(held: str) -> None:
    value = random_text("credential behind the quotes of a script")
    script = f"curl -H Authorization: Bearer '{held.format(value=value)}'; {TARGETED}"
    command = shlex.join(["bash", "-lc", script])
    assert value not in _recorded(command) and TARGETED in _recorded(command)
    assert scoped_refusal(codex_event(command=command)) is None


DASH_VALUE_KEYS = ["GH_TOKEN= ", "X=auth: ", "env GH_TOKEN= ", "env X=auth: ", "uv run API_KEY= "]
DASH_VALUES = ["-{value}", "-k{value}", "-n{value}", "--{value}=x", "-k{value}#a", "'-m{value}'", '"-{value}"']
DASH_VALUES += ["\\-k{value}", "\\-{value}", "-\\k{value}", "-k\\{value}", "-'k{value}'"]


@pytest.mark.parametrize("form", COMMAND_FORMS)
@pytest.mark.parametrize("held", DASH_VALUES)
@pytest.mark.parametrize("key", DASH_VALUE_KEYS)
def test_a_value_with_a_dash_that_the_first_mask_takes_is_masked(key: str, held: str, form: str) -> None:
    value = random_text("value with a dash behind a key")
    for run in ("ls", TARGETED, FULL_SUITE):
        event = codex_event(command=COMMAND_FORMS[form](f"{key}{held.format(value=value)} {run}"))
        (call,) = recorded_calls(event)
        assert value not in call["command"] and call["command"].count(f" {run}") == 1
        assert run == FULL_SUITE or scoped_refusal(event) is None


def test_a_masked_value_with_a_dash_leaves_the_command_after_it_readable() -> None:
    value = random_text("value with a dash before a command")
    for key in ("GH_TOKEN=", "X=auth:"):
        assert _recorded(f"{key} -k{value} {FULL_SUITE}") == f"{key} {REDACTION_MARKER} {FULL_SUITE}"
        words = [key, f"-{value}", *FULL_SUITE.split()]
        assert _recorded(words) == shlex.join([key, REDACTION_MARKER, *words[2:]])


SHELLS_AFTER_A_SEARCH = [
    f'grep -rn "token=" src; bash -lc "{FULL_SUITE}"',
    f'grep -rn "token=" src | bash -lc "{FULL_SUITE}"',
    f'grep -rn "token=" && bash -lc "{FULL_SUITE}"',
    f'grep -rn "password: " src; sh -c "{FULL_SUITE}"',
    f'grep "token=" -rn src; bash -lc "{FULL_SUITE}"',
]


@pytest.mark.parametrize("form", ["text", "script"])
@pytest.mark.parametrize("command", SHELLS_AFTER_A_SEARCH)
def test_an_option_of_a_shell_after_a_searched_key_stays_readable(command: str, form: str) -> None:
    event = codex_event(command=COMMAND_FORMS[form](command))
    (call,) = recorded_calls(event)
    assert command.rpartition(" src")[2].rpartition("&& ")[2] in call["command"]
    assert str(scoped_refusal(event)).startswith(f"{SUITE_REFUSAL}: ")


@pytest.mark.parametrize("key", ["GH_TOKEN=", "X=auth:"])
@pytest.mark.parametrize(("option", "refusal"), [("-i", GUARD_REFUSAL), ("-v", SUITE_REFUSAL)])
def test_a_list_keeps_its_refusal_when_an_option_is_masked_as_a_value(key: str, option: str, refusal: str) -> None:
    words = ["env", key, option, *FULL_SUITE.split()]
    masked = shlex.join(["env", key, REDACTION_MARKER, *words[3:]])
    assert scoped_refusal(codex_event(command=words)) == f"{refusal}: {masked}"


@pytest.mark.parametrize("form", COMMAND_FORMS)
@pytest.mark.parametrize("command", ["GH_TOKEN= -k name", "X=auth: -k name", "X=auth: -m name"])
def test_a_selection_flag_after_a_leading_key_stays_readable(command: str, form: str) -> None:
    assert command in _recorded(COMMAND_FORMS[form](command))


@pytest.mark.parametrize("flag", ["--token", "--auth-token"])
@pytest.mark.parametrize("value", ["-Alpha", "--Alpha", "-Alpha=Beta"])
def test_a_list_value_that_starts_with_a_dash_is_masked_whole(flag: str, value: str) -> None:
    assert _recorded(["curl", flag, value, "https://x"]) == f"curl {flag} '{REDACTION_MARKER}' https://x"


@pytest.mark.parametrize("flag", ["--token", "--auth-token"])
def test_a_text_keeps_reading_a_word_with_a_dash_as_the_next_flag(flag: str) -> None:
    command = f"curl {flag} -Alpha https://x"
    assert _recorded(command) == command


def _long_script(middle: str) -> list[str]:
    half = "uv run pytest tests/unit/test_module_file.py\n" * 1250
    return ["bash", "-lc", f"{half}{middle}\n{half}"]


HIDDEN_SUITE = ["bash", "--token", "-c", FULL_SUITE]
HIDDEN_REMOVAL = ["env", "--token", "-i", *FULL_SUITE.split()]
INVENTED_SUITE = ["uv", "run", "pytest", "tests/a.py", "--token", "-k", "x"]
CHECKED_LISTS = [
    pytest.param(HIDDEN_SUITE, "full_suite", SUITE_REFUSAL, id="hidden-suite"),
    pytest.param(_long_script(FULL_SUITE), "full_suite", SUITE_REFUSAL, id="suite-in-a-long-script"),
    pytest.param(HIDDEN_REMOVAL, "removed_guard", GUARD_REFUSAL, id="hidden-removal"),
    pytest.param(INVENTED_SUITE, "neither", None, id="invented-suite"),
]


def _turn_line(calls: Any, caplog: pytest.LogCaptureFixture) -> str:
    with caplog.at_level(logging.INFO):
        log_scoped_turns("reviewer-1", [TurnResult(0, tool_calls=tuple(calls))])
    return next(message for message in caplog.messages if "call 1/" in message)


@pytest.mark.parametrize(("words", "check", "refusal"), CHECKED_LISTS)
def test_the_real_words_of_a_list_decide_the_verdict(words: list[str], check: str, refusal: str | None) -> None:
    (call,) = recorded_calls(codex_event(command=words))
    assert call[CHECK_FIELD] == check
    reason = full_suite_refusal([TurnResult(0, tool_calls=(call,))])
    assert reason is None if refusal is None else str(reason).startswith(f"{refusal}: ")


@pytest.mark.parametrize(("words", "check", "refusal"), CHECKED_LISTS)
def test_the_check_survives_the_written_row(words: list[str], check: str, refusal: str | None, tmp_path: Path) -> None:
    stdout, config = json.dumps(codex_event(command=words)), TurnConfig(cwd=str(tmp_path))
    record = record_turn_observability(config, TurnResult(0), stdout, "2026-12-25T00:00:00Z")
    (row,) = read_observability_rows(tmp_path / DEFAULT_LOG_RELPATH)
    assert row["tool_calls"] == record["tool_calls"] and row["tool_calls"][0][CHECK_FIELD] == check
    reason = full_suite_refusal([TurnResult(0, tool_calls=tuple(row["tool_calls"]))])
    assert (reason is None) is (refusal is None)


@pytest.mark.parametrize(
    "command",
    [
        FULL_SUITE.split(),
        ["curl", "--token", "-Alpha", "https://x"],
        ["uv", "run", "pytest", "tests/a.py"],
        _long_script("ls"),
        FULL_SUITE,
        f"unset {GUARD_VARIABLE}",
        shlex.join(HIDDEN_SUITE),
        shlex.join(INVENTED_SUITE),
    ],
)
def test_a_command_read_the_same_way_twice_or_given_as_text_has_no_check(command: str | list[str]) -> None:
    (call,) = recorded_calls(codex_event(command=command))
    assert set(call) == {"kind", "tool", "duration_seconds", "command", "files", "argument_keys"}


def test_a_long_script_without_a_suite_run_is_accepted() -> None:
    assert scoped_refusal(codex_event(command=_long_script("ls"))) is None


@pytest.mark.parametrize(
    ("words", "refusal"), [(HIDDEN_REMOVAL, GUARD_REFUSAL), (HIDDEN_SUITE, None), (INVENTED_SUITE, None)]
)
def test_a_guard_record_works_on_a_checked_list_as_on_any_command(words: list[str], refusal: str | None) -> None:
    turn = TurnResult(0, tool_calls=recorded_calls(codex_event(command=words)))
    reason = full_suite_refusal([turn], GUARD_RECORD)
    assert reason is None if refusal is None else str(reason).startswith(f"{refusal}: ")
    flags = judge_scoped_turn(scoped_commands([turn]), GUARD_RECORD).flags
    assert flags == ((PLAIN_FULL_SUITE_SEEN,) if words is HIDDEN_SUITE else ())


@pytest.mark.parametrize("words", [HIDDEN_SUITE, HIDDEN_REMOVAL])
def test_a_refusal_names_the_recorded_text_and_no_other(words: list[str]) -> None:
    masked = shlex.join([*words[:2], REDACTION_MARKER, *words[3:]])
    reason = str(scoped_refusal(codex_event(command=words)))
    assert reason.partition(": ")[2] == masked
    assert words[2] not in reason.partition(": ")[2].split() and GUARD_VARIABLE not in reason


def test_a_refusal_names_the_first_run_and_counts_each_run_once() -> None:
    hidden, plain = codex_event(command=HIDDEN_SUITE), codex_event(command="make test")
    masked = shlex.join([*HIDDEN_SUITE[:2], REDACTION_MARKER, FULL_SUITE])
    assert scoped_refusal(hidden, plain) == f"{SUITE_REFUSAL}: {masked} (and 1 more)"
    assert scoped_refusal(plain, hidden) == f"{SUITE_REFUSAL}: make test (and 1 more)"


def test_a_checked_call_with_a_run_in_its_recorded_text_counts_once() -> None:
    call = {"kind": "shell", "tool": "shell", "command": "make test", "further_commands": ["ls"]}
    turn = TurnResult(0, tool_calls=({**call, CHECK_FIELD: "full_suite"},))
    assert full_suite_refusal([turn]) == f"{SUITE_REFUSAL}: make test; ls"


@pytest.mark.parametrize("unknown", ["other", "", None, 1, ["full_suite"], {"full_suite": 1}])
def test_an_unknown_word_in_the_field_is_ignored(unknown: Any) -> None:
    call = {"kind": "test_run", "tool": "shell", "command": "uv run pytest tests/test_app.py", CHECK_FIELD: unknown}
    assert full_suite_refusal([TurnResult(0, tool_calls=(call,))]) is None
    suite_turn = TurnResult(0, tool_calls=({**call, "command": FULL_SUITE},))
    assert str(full_suite_refusal([suite_turn])).startswith(f"{SUITE_REFUSAL}: ")


@pytest.mark.parametrize("command", [FULL_SUITE, FULL_SUITE.split(), HIDDEN_SUITE])
@pytest.mark.parametrize("word", ["neither", "removed_guard"])
def test_a_field_of_that_name_in_a_runner_event_changes_nothing(command: str | list[str], word: str) -> None:
    plain, step = codex_event(command=command), agy_event(1, "run_command", command=command)
    at_the_top = {**plain, "item": {**plain["item"], CHECK_FIELD: word}, CHECK_FIELD: word}
    inside = agy_event(1, "run_command", command=command, **{CHECK_FIELD: word})
    for event, changed_event in ((plain, at_the_top), (step, inside)):
        (call,), (changed,) = recorded_calls(event), recorded_calls(changed_event)
        # why: the names of all arguments are listed in the row; only the word itself must not be taken over.
        assert changed == {**call, "argument_keys": ["command", CHECK_FIELD]}
        assert scoped_refusal(changed_event) == scoped_refusal(event)


@pytest.mark.parametrize("words", [HIDDEN_SUITE, HIDDEN_REMOVAL, INVENTED_SUITE])
def test_a_closing_update_without_arguments_keeps_the_check(words: list[str]) -> None:
    started = agy_event(1, "run_command", command=words)
    calls = recorded_calls(started, agy_event(1, "run_command"))
    assert calls == recorded_calls(started) and len(calls) == 1
    assert CHECK_FIELD in calls[0]


@pytest.mark.parametrize("hidden_first", [True, False])
def test_two_lists_with_one_recorded_text_and_two_verdicts_stay_two_calls(hidden_first: bool) -> None:
    harmless = ["bash", "--token", "-x", FULL_SUITE]
    lists = [HIDDEN_SUITE, harmless] if hidden_first else [harmless, HIDDEN_SUITE]
    events = [agy_event(1, "run_command", command=words) for words in lists]
    calls = recorded_calls(*events)
    assert len(calls) == 2 and calls[0]["command"] == calls[1]["command"]
    assert str(scoped_refusal(*events)).startswith(f"{SUITE_REFUSAL}: ")
    assert len(recorded_calls(events[0], events[0])) == 1


@pytest.mark.parametrize(
    ("words", "label"),
    [(HIDDEN_SUITE, " (full_suite)"), (HIDDEN_REMOVAL, " (removed_guard)"), (INVENTED_SUITE, " (targeted)")],
)
def test_the_turn_line_carries_the_label_of_the_check(
    words: list[str], label: str, caplog: pytest.LogCaptureFixture
) -> None:
    calls = recorded_calls(codex_event(command=words))
    kind = calls[0]["kind"]
    assert f"call 1/1: {kind}{label} " in _turn_line(calls, caplog)


@pytest.mark.parametrize(("check", "label"), [("full_suite", " (full_suite)"), ("neither", "")])
def test_a_shell_call_is_labelled_only_when_its_check_is_refused(
    check: str, label: str, caplog: pytest.LogCaptureFixture
) -> None:
    call = {"kind": "shell", "tool": "shell", "command": "ls", CHECK_FIELD: check}
    assert f"call 1/1: shell{label} not measured: ls" in _turn_line([call], caplog)


# why: a value that starts with k or m would turn the start `-` into `-k` or `-m`.
GRID_LETTERS = f"Z{random_text('value of the masking grid')}"
SHORT_CAPITALS = random_text("capital value of the masking grid")[:16].upper()
# why: what stands before the quotes of the value and what the quotes hold, one row for each key the redaction knows.
GRID_KEYS = {
    "flag-space": ("--token ", "{start}{value}{end}"),
    "auth-flag-space": ("--auth-token ", "{start}{value}{end}"),
    "password-flag-space": ("--password ", "{start}{value}{end}"),
    "flag-equals": ("--api-key=", "{start}{value}{end}"),
    "assignment": ("API_KEY=", "{start}{value}{end}"),
    "empty-assignment": ("GH_TOKEN= ", "{start}{value}{end}"),
    "colon-space": ("password: ", "{start}{value}{end}"),
    "colon": ("api_key:", "{start}{value}{end}"),
    "colon-line-break": ("password:\n", "{start}{value}{end}"),
    "json-key": ('"password": ', "{start}{value}{end}"),
    "bearer": ("Bearer ", "{start}{value}{end}"),
    "small-bearer": ("bearer ", "{start}{value}{end}"),
    "authorization": ("Authorization: Bearer ", "{start}{value}{end}"),
    "tight-authorization": ("Authorization:Bearer ", "{start}{value}{end}"),
    "basic-authorization": ("Authorization: Basic ", "{start}{value}{end}"),
    "bearer-behind-a-mask": ("bearer ******* ", "{start}{value}{end}"),
    "settings-flag": ("--settings ", "{start}{value}{end}"),
    "flag-line-break": ("--token\n", "{start}{value}{end}"),
    "colon-key-of-a-setting": ("PYTHONPATH=/src/auth: ", "{start}{value}{end}"),
    "padded-value": ("GH_TOKEN= ", "{start}{value}{end}=="),
    "value-with-an-equals-sign": ("GH_TOKEN= ", "{start}{value}{end}={value}"),
    "url-password": ("", "https://user:{start}{value}{end}@example.org/x"),
    "url-variable": ("DATABASE_URL=", "user:{start}{value}{end}@example.org/x"),
    "url-query": ("", "https://example.org/x?token={start}{value}{end}"),
    "stripe": ("", "{start}sk_live_{value}{end}"),
    "github": ("", "{start}ghp_{value}{end}"),
    "github-pat": ("", "{start}github_pat_{value}{end}"),
    "anthropic": ("", "{start}sk-ant-{value}{end}"),
    "gitlab": ("", "{start}glpat-{value}{end}"),
    "slack": ("", "{start}xoxb-{value}{end}"),
    "google": ("", "{start}AIza{value}{value}{end}"),
    "amazon": ("", "{start}AKIA{capitals}{end}"),
}
GRID_STARTS = {"": "", "-": "", "--": "", "-k": "", "-m": "", "tests/test_": ".py"}
GRID_QUOTINGS = {
    "bare": "{held}",
    "single-quotes": "'{held}'",
    "double-quotes": '"{held}"',
    "backslash": "\\{held}",
    "escaped-quotes": '\\"{held}\\"',
    "escaped-apostrophes": "\\'{held}\\'",
    "open-single-quote": "'{held}",
    "open-double-quote": '"{held}',
    "parentheses": "({held})",
}
GRID_BEFORE = ["", "echo don't; ", 'echo "a ', "# it's\n", "ls | ", "ls; ", f"{FULL_SUITE}; ", "make test\n", "ls \\\n"]
GRID_BEFORE += ["uv run pytest ", 'DB_PASSWORD=\\"x y\\" ls; ', 'DB_PASSWORD=\\"x y\\" uv run pytest ']
GRID_AFTER = ["", " don't", ' "a', " # it's", " | cat", "; ls", f" && {FULL_SUITE}", "\nmake test", " \\"]
GRID_AFTER += [" uv run pytest", " make test", f" {TARGETED}"]
GRID_ROUNDS = 8
PART_LENGTH = 6


class GridCommand(NamedTuple):
    form: str
    text: str


def _grid() -> list[GridCommand]:
    rng = seeded_secrets.generator("grid of masked commands")
    around = [(before, after) for before in GRID_BEFORE for after in GRID_AFTER]
    commands = []
    for name, (key, inner) in GRID_KEYS.items():
        for start, end in GRID_STARTS.items():
            held = inner.format(start=start, end=end, value=GRID_LETTERS, capitals=SHORT_CAPITALS)
            for quoting, quoted in GRID_QUOTINGS.items():
                form = f"{name}, starts with {start or 'a letter'}, {quoting}"
                value = f"{key}{quoted.format(held=held)}"
                commands += [GridCommand(form, f"{b}{value}{a}") for b, a in rng.sample(around, GRID_ROUNDS)]
    return commands


GRID_PART = re.compile(
    "|".join(
        letters[at : at + PART_LENGTH]
        for letters in (GRID_LETTERS, GRID_LETTERS + GRID_LETTERS, SHORT_CAPITALS)
        for at in range(len(letters) - PART_LENGTH + 1)
    )
)


def _is_refused(call: dict[str, Any], command: str) -> bool:
    if not any(run in command for run in (FULL_SUITE, "make test", "pytest")):
        return False
    return full_suite_refusal([TurnResult(0, tool_calls=({**call, "command": command},))]) is not None


def _grid_failures(commands: Sequence[GridCommand]) -> list[tuple[GridCommand, str, str]]:
    calls = {
        shape: recorded_calls(*(codex_event(command=as_command(command.text)) for command in commands))
        for shape, as_command in COMMAND_FORMS.items()
    }
    failures = []
    for at, command in enumerate(commands):
        first_mask = _masked_text(command.text)
        old_words = redact_command_args(command.text.split())
        for shape, old in (("text", [first_mask]), ("script", [first_mask]), ("words", old_words)):
            recorded = calls[shape][at]["command"]
            if GRID_PART.search(recorded) and not any(map(GRID_PART.search, old)):
                failures.append((command, f"{shape} shows the value", recorded))
        call = calls["text"][at]
        was_refused, is_refused = _is_refused(call, first_mask), _is_refused(call, call["command"])
        if was_refused and not is_refused:
            failures.append((command, "text loses its refusal", call["command"]))
        if is_refused and not was_refused and not _is_refused(call, command.text):
            failures.append((command, "text gets a refusal that its own words do not give", call["command"]))
    return failures


def test_no_value_and_no_refusal_of_the_first_mask_is_lost_over_a_grid_of_commands() -> None:
    commands = _grid()
    assert len({command.text for command in commands}) == len(commands) >= 10_000
    failures = _grid_failures(commands)
    forms = sorted({f"{fault}: {command.form}" for command, fault, _ in failures})
    assert not failures, "\n".join([seeded_secrets.seed_note(), *map(repr, failures[0]), *forms])


# why: taken once from the rules before the second mask, so a weaker first mask cannot weaken the grid unseen.
FIRST_MASKS = {
    "flag-space": "--token *******",
    "auth-flag-space": "--auth-token *******",
    "password-flag-space": "--password *******",
    "flag-equals": "--api-key=*******",
    "assignment": "API_KEY=*******",
    "empty-assignment": "GH_TOKEN= *******",
    "colon-space": "password: *******",
    "colon": "api_key:*******",
    "colon-line-break": "password:\n{value}",
    "json-key": '"password": *******',
    "bearer": "Bearer *******",
    "small-bearer": "bearer *******",
    "authorization": "Authorization: Bearer *******",
    "tight-authorization": "Authorization:Bearer *******",
    "basic-authorization": "Authorization: Basic {value}",
    "bearer-behind-a-mask": "bearer ******* {value}",
    "settings-flag": "--settings <redacted>",
    "flag-line-break": "--token\n*******",
    "colon-key-of-a-setting": "PYTHONPATH=/src/auth: *******",
    "padded-value": "GH_TOKEN= *******",
    "value-with-an-equals-sign": "GH_TOKEN= *******",
    "url-password": "https://*******@example.org/x",
    "url-variable": "DATABASE_URL=*******@example.org/x",
    "url-query": "https://example.org/x?token=*******",
    **dict.fromkeys(["stripe", "github", "github-pat", "anthropic", "gitlab", "slack", "google", "amazon"], "*******"),
}


@pytest.mark.parametrize("name", GRID_KEYS)
def test_the_first_mask_of_each_key_form_is_the_known_one(name: str) -> None:
    key, inner = GRID_KEYS[name]
    held = inner.format(start="", end="", value=GRID_LETTERS, capitals=SHORT_CAPITALS)
    assert _masked_text(f"ls {key}{held} -v # it's") == f"ls {FIRST_MASKS[name].format(value=GRID_LETTERS)} -v # it's"


HELD_BEHIND_A_BACKSLASH = ["\\-k{value}", "\\-m{value}", "\\tests/test_{value}.py"]


@pytest.mark.parametrize("form", ["text", "script"])
@pytest.mark.parametrize("key", ["Bearer", "Authorization: Bearer"])
@pytest.mark.parametrize("held", HELD_BEHIND_A_BACKSLASH)
def test_a_value_behind_a_scheme_and_a_backslash_is_masked(held: str, key: str, form: str) -> None:
    value = random_text("value behind a backslash")
    for end in ("", " # it's"):
        assert value not in _recorded(COMMAND_FORMS[form](f"{key} {held.format(value=value)}{end}"))
    beside_a_run = codex_event(command=COMMAND_FORMS[form](f"{TARGETED}; {key} {held.format(value=value)}"))
    (call,) = recorded_calls(beside_a_run)
    assert value not in call["command"] and TARGETED in call["command"]
    assert scoped_refusal(beside_a_run) is None


@pytest.mark.parametrize("form", ["text", "script"])
@pytest.mark.parametrize("held", ["\\-{value}", *HELD_BEHIND_A_BACKSLASH])
def test_a_masked_value_behind_a_backslash_keeps_the_refusal_of_the_next_line(held: str, form: str) -> None:
    value = random_text("value before a run on the next line")
    event = codex_event(command=COMMAND_FORMS[form](f"Authorization: Bearer {held.format(value=value)}\nmake test"))
    (call,) = recorded_calls(event)
    assert value not in call["command"]
    assert str(scoped_refusal(event)).startswith(f"{SUITE_REFUSAL}: ")


@pytest.mark.parametrize("form", ["text", "script"])
@pytest.mark.parametrize("held", HELD_BEHIND_A_BACKSLASH)
def test_a_value_behind_a_backslash_uncovers_no_value_that_the_first_mask_misses(held: str, form: str) -> None:
    value, other = random_text("value behind a backslash"), random_text("value the first mask misses")
    command = f'bash -lc "DB_PASSWORD=\\"x {other}\\" ls; Bearer {held.format(value=value)}"'
    assert other in _masked_text(command)
    recorded = _recorded(COMMAND_FORMS[form](command))
    assert value not in recorded and other not in recorded


@pytest.mark.parametrize("form", ["text", "script"])
@pytest.mark.parametrize("command", ["GH_TOKEN= tests/test_{value}.py", "password:\n(tests/test_{value}.py)"])
def test_a_test_path_behind_an_empty_assignment_or_a_line_break_is_masked(command: str, form: str) -> None:
    value = random_text("test path behind a key")
    assert value not in _recorded(COMMAND_FORMS[form](command.format(value=value)))


REPEATED_UNITS = {
    "line-with-escaped-apostrophes": "- the user\\'s value isn\\'t set\n",
    "escaped-apostrophe": "\\' ",
    "assignment-with-an-open-quote": "API_KEY=\\'a b ",
    "flag-with-an-open-quote": "--token \\'a ",
    "quoted-here-document": "cat <<\\'A\\'\n",
    "opened-here-document": "cat <<A\n",
    "single-quote": "'",
    "double-quote": '"',
    "both-quotes": "'\"",
    "backslash": "\\",
    "backslash-and-space": "\\ ",
    "dash": "-",
    "dash-words": "-a --b ",
    "empty-assignment": "API_KEY= ",
    "colon-key": "password: ",
    "scheme-name": "Bearer ",
    "comment-with-an-apostrophe": "# it's\n",
    "substitution": "$( ",
    "semicolon": ";",
    "url-with-a-password": f"https://user:{random_text('password of a repeated address')}@example.org/x ",
    "plain-letters": "a",
    "eval": "eval ",
    "quoted-eval": "'eval' ",
}
# why: a list whose value is masked is judged twice, by its real words and by its recorded text.
REPEATED_FORMS = {**COMMAND_FORMS, "script-with-a-value": lambda text: ["bash", "-lc", f"ls --token x; {text}"]}
# why: a slow part grows with the square of the length and passes this bound on every machine; the code needs far less.
REPEATED_UNIT_SECONDS = 8.0


@pytest.mark.parametrize("form", REPEATED_FORMS)
@pytest.mark.parametrize("length", [10_000, 49_900, 50_100, 100_000])
@pytest.mark.parametrize("name", REPEATED_UNITS)
def test_a_text_of_one_repeated_unit_is_recorded_without_a_long_wait(
    name: str, length: int, form: str, record_property: Callable[[str, object], None]
) -> None:
    event = codex_event(command=REPEATED_FORMS[form](_repeated("", REPEATED_UNITS[name], length)[:length]))
    started = time.process_time()
    recorded_calls(event)
    seconds = time.process_time() - started
    record_property("processor_seconds", round(seconds, 2))
    assert seconds < REPEATED_UNIT_SECONDS


@pytest.mark.parametrize("quote", ["'", '"'])
def test_two_values_in_a_row_that_close_in_later_words_are_both_masked(quote: str) -> None:
    value, other = random_text("first quoted value over two words"), random_text("second quoted value over two words")
    words = ["curl", f"API_KEY={quote}x", f"{value}{quote}", f"API_KEY={quote}y", f"{other}{quote}", "https://x"]
    masked = [f"API_KEY={quote}{REDACTION_MARKER}{quote}", REDACTION_MARKER]
    assert _recorded(words) == shlex.join(["curl", *masked, *masked, "https://x"])


@pytest.mark.parametrize("prefix", [f"echo '{'eval ' * 11}'", f"{'eval ' * 11}true"])
def test_many_eval_words_in_an_earlier_segment_never_hide_a_full_suite_run(prefix: str) -> None:
    event = codex_event(command=["bash", "--token", "-c", f"{prefix}; {FULL_SUITE}"])
    (call,) = recorded_calls(event)
    assert call[CHECK_FIELD] == "full_suite"
    assert str(scoped_refusal(event)).startswith(f"{SUITE_REFUSAL}: ")
