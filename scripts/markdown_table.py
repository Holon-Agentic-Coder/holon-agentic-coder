from __future__ import annotations

from collections.abc import Iterable


# why: standard library only and Python 3.9 syntax, so every CI script can import it without a uv sync.
def markdown_row(cells: Iterable[str]) -> str:
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"
