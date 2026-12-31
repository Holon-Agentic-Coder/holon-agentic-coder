from __future__ import annotations

import shlex
import time

import pytest
from sandbox_executor.recorded_command_text import MAX_TWICE_MASKED_LENGTH
from sandbox_executor.redaction import REDACTION_MARKER

from tests.review_scoped_fixtures import codex_event, random_text, recorded_calls, scoped_refusal

SUITE_REFUSAL = "scoped review ran the full test suite"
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
    started = time.perf_counter()
    (call,) = recorded_calls(event)
    assert time.perf_counter() - started < RECORDING_SECONDS
    assert call["command"].count("uv run pytest ") >= 1
    assert "abc" not in call["command"] and "API_KEY=x" not in call["command"]
    assert scoped_refusal(event) is None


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


@pytest.mark.parametrize("flag", ["--token", "--auth-token"])
@pytest.mark.parametrize("value", ["-Alpha", "--Alpha", "-Alpha=Beta"])
def test_a_list_value_that_starts_with_a_dash_is_masked_whole(flag: str, value: str) -> None:
    assert _recorded(["curl", flag, value, "https://x"]) == f"curl {flag} '{REDACTION_MARKER}' https://x"


@pytest.mark.parametrize("flag", ["--token", "--auth-token"])
def test_a_text_keeps_reading_a_word_with_a_dash_as_the_next_flag(flag: str) -> None:
    command = f"curl {flag} -Alpha https://x"
    assert _recorded(command) == command
