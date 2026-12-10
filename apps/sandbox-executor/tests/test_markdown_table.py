from __future__ import annotations

from collections.abc import Callable, Iterable

import pytest
from sandbox_executor import markdown_table as package_markdown_table

from scripts import markdown_table as script_markdown_table

RENDERERS = [package_markdown_table.markdown_row, script_markdown_table.markdown_row]


@pytest.mark.parametrize("markdown_row", RENDERERS, ids=["package", "scripts"])
def test_every_cell_has_its_pipes_escaped(markdown_row: Callable[[Iterable[str]], str]) -> None:
    assert markdown_row(("a|b", "c", "|d|")) == "| a\\|b | c | \\|d\\| |"


@pytest.mark.parametrize("markdown_row", RENDERERS, ids=["package", "scripts"])
def test_a_row_opens_and_closes_with_a_pipe(markdown_row: Callable[[Iterable[str]], str]) -> None:
    assert markdown_row(["only"]) == "| only |"
