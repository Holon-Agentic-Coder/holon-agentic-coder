from __future__ import annotations

from pathlib import Path

import pytest

DOCS_PATH = Path(__file__).resolve().parents[3] / "docs" / "executor" / "agent_credentials_requirements.md"
DOCTOR_ENVIRONMENT_HEADING = "##### `holon doctor` environment section"
GATEWAY_LEVERS = (
    "Prefix cache enable switch",
    "Disk block cache budget",
    "Keep-warm TTL window",
    "Prefill step size",
    "Prefill batch size",
)
PREFILL_CACHE_STATES = ("off", "cold", "warm")
OWNERSHIP_STATEMENT = "never read or written by holon"


def _doctor_environment_section() -> str:
    lines = DOCS_PATH.read_text(encoding="utf-8").splitlines()
    assert lines.count(DOCTOR_ENVIRONMENT_HEADING) == 1
    section_lines = lines[lines.index(DOCTOR_ENVIRONMENT_HEADING) + 1 :]
    next_heading = next((index for index, line in enumerate(section_lines) if line.startswith("#")), len(section_lines))
    return "\n".join(section_lines[:next_heading])


def _lever_table_rows() -> list[str]:
    return [line for line in _doctor_environment_section().splitlines() if line.startswith("|")]


def _first_cell(table_row: str) -> str:
    return table_row.split("|")[1].strip()


@pytest.mark.parametrize("lever", GATEWAY_LEVERS)
def test_lever_table_has_exactly_one_row_for_each_gateway_lever(lever: str) -> None:
    rows_for_lever = [row for row in _lever_table_rows() if _first_cell(row).startswith(lever)]
    assert len(rows_for_lever) == 1


@pytest.mark.parametrize("state", PREFILL_CACHE_STATES)
def test_lever_table_names_each_prefill_cache_state_as_a_code_span(state: str) -> None:
    assert f"`{state}`" in "\n".join(_lever_table_rows())


def test_section_states_that_holon_never_reads_or_writes_the_gateway_levers() -> None:
    assert OWNERSHIP_STATEMENT in " ".join(_doctor_environment_section().split())
