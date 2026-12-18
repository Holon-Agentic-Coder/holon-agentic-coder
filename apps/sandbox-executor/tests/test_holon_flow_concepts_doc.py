from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
from sandbox_executor.cli import build_parser

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
CONCEPTS_DOC_PATH = REPOSITORY_ROOT / "docs" / "holon_flow_concepts.md"
README_PATH = REPOSITORY_ROOT / "README.md"
SECTION_HEADINGS = (
    "## 1. What the Holon Flow is",
    "## 2. The six lifecycle phases",
    "## 3. Branch hierarchy and naming",
    "## 4. System of record",
    "## 5. Execution playbook",
    "## 6. Boundaries",
)
PLAYBOOK_COMMANDS = ("flow", "intent", "plan", "execute", "review-loop", "calibrate")
COMMAND_MENTION = re.compile(r"(?<![\w-])holon ([a-z][a-z-]*)")
LINK_TARGET = re.compile(r"\]\(([^)#]*)(?:#[^)]*)?\)")
PARAGRAPH_BREAK = re.compile(r"\n\s*\n")
CODE_FENCE = "```"
COMMAND_LINE_PREFIXES = ("holon ", "./holon ")
CONCEPTS_DOC_LINK = "](docs/holon_flow_concepts.md)"
HIDDEN_FLOW_GUIDE_LINK = "](.agents/holon_flow.md)"


def _concepts_doc_text() -> str:
    return CONCEPTS_DOC_PATH.read_text(encoding="utf-8")


def _command_names(text: str) -> set[str]:
    return set(COMMAND_MENTION.findall(text))


def _is_registered_command(name: str) -> bool:
    # why: --help is the public way to ask the parser whether a subcommand exists; it exits 0 only for a known name.
    try:
        build_parser().parse_args([name, "--help"])
    except SystemExit as parser_exit:
        return parser_exit.code == 0
    return False


def _fenced_command_lines(text: str) -> list[str]:
    command_lines: list[str] = []
    inside_fence = False
    for line in (raw_line.strip() for raw_line in text.splitlines()):
        if line.startswith(CODE_FENCE):
            inside_fence = not inside_fence
        elif inside_fence and line.startswith(COMMAND_LINE_PREFIXES):
            command_lines.append(line)
    return command_lines


def _parser_accepts(command_line: str) -> bool:
    arguments_after_program_name = shlex.split(command_line)[1:]
    try:
        build_parser().parse_args(arguments_after_program_name)
    except SystemExit:
        return False
    return True


def _relative_link_targets(text: str) -> list[str]:
    return [target for target in LINK_TARGET.findall(text) if target]


def _resolves_to_repository_file(link_target: str) -> bool:
    linked_path = (CONCEPTS_DOC_PATH.parent / link_target).resolve()
    return linked_path.is_file() and linked_path.is_relative_to(REPOSITORY_ROOT)


def test_level_two_headings_are_exactly_the_six_sections_in_order() -> None:
    level_two_headings = tuple(line for line in _concepts_doc_text().splitlines() if line.startswith("## "))
    assert level_two_headings == SECTION_HEADINGS


def test_every_named_command_is_registered_in_the_cli() -> None:
    unregistered = sorted(name for name in _command_names(_concepts_doc_text()) if not _is_registered_command(name))
    assert unregistered == []


@pytest.mark.parametrize("command", PLAYBOOK_COMMANDS)
def test_each_playbook_command_is_named(command: str) -> None:
    assert command in _command_names(_concepts_doc_text())


def test_command_detection_reports_a_name_the_cli_does_not_register() -> None:
    assert _command_names("Run `holon frobnicate` before the review.") == {"frobnicate"}
    assert not _is_registered_command("frobnicate")


def test_every_fenced_command_line_parses_with_the_cli_parser() -> None:
    command_lines = _fenced_command_lines(_concepts_doc_text())
    assert command_lines
    rejected = [command_line for command_line in command_lines if not _parser_accepts(command_line)]
    assert rejected == []


def test_every_link_resolves_to_a_file_inside_the_repository() -> None:
    link_targets = _relative_link_targets(_concepts_doc_text())
    assert link_targets
    unresolved = [target for target in link_targets if not _resolves_to_repository_file(target)]
    assert unresolved == []


def test_readme_links_the_reference_beside_the_flow_guide_link() -> None:
    paragraphs = PARAGRAPH_BREAK.split(README_PATH.read_text(encoding="utf-8"))
    flow_guide_paragraphs = [paragraph for paragraph in paragraphs if HIDDEN_FLOW_GUIDE_LINK in paragraph]
    assert len(flow_guide_paragraphs) == 1
    assert CONCEPTS_DOC_LINK in flow_guide_paragraphs[0]
