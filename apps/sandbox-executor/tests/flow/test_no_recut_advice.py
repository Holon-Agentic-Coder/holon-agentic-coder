from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import sandbox_executor
from sandbox_executor import cli

RECUT_INSTRUCTION = re.compile(r"\bre-?cuts?\s+(the|of|is|this)\b|\b(a|to|must)\s+re-?cut\b", re.IGNORECASE)
MAY_NAME_A_RECUT = frozenset({"flow/recut_guard.py", "flow/stage_status.py"})
PACKAGE_ROOT = Path(next(iter(sandbox_executor.__path__)))


def _string_constants(source: Path) -> list[str]:
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _recut_instructions() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for source in sorted(PACKAGE_ROOT.rglob("*.py")):
        relative = source.relative_to(PACKAGE_ROOT).as_posix()
        if relative in MAY_NAME_A_RECUT:
            continue
        found.extend((relative, text) for text in _string_constants(source) if RECUT_INSTRUCTION.search(text))
    return found


def _flow_help(capsys: pytest.CaptureFixture[str]) -> str:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["flow", "--help"])
    rendered = capsys.readouterr().out
    return re.sub(r"re-\s+cut", "re-cut", " ".join(rendered.split()))


@pytest.mark.parametrize(
    "text",
    [
        "a re-cut of the intent or plan is required",
        "The coordinator re-cuts the PR",
        "you must re-cut",
        "recut the flow",
    ],
)
def test_the_pattern_matches_a_recut_instruction(text: str) -> None:
    assert RECUT_INSTRUCTION.search(text)


@pytest.mark.parametrize("text", ["halted-needs-recut", "this re-cut supersedes", "the 'recut' object"])
def test_the_pattern_ignores_a_status_or_a_flag_description(text: str) -> None:
    assert RECUT_INSTRUCTION.search(text) is None


def test_no_engine_message_instructs_a_recut() -> None:
    found = _recut_instructions()

    assert not found, "\n".join(f"{path}: {text!r}" for path, text in found)


def test_flow_cli_help_does_not_instruct_a_recut(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COLUMNS", "400")

    help_text = _flow_help(capsys)

    assert "--amend-intent" in help_text
    assert RECUT_INSTRUCTION.search(help_text) is None
