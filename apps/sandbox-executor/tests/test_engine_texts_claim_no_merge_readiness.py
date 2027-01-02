from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

_CLAIM = re.compile(
    r"(?<!not )(?<!not verified as )\b(ready\s+(for|to)\s+([\w']+\s+){0,4}?merge|pr\s+ready\s+for)", re.IGNORECASE
)


def _texts(path: Path) -> Iterator[str]:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.JoinedStr):
            yield "".join(str(part.value) if isinstance(part, ast.Constant) else "x" for part in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


# why: slot_lifecycle.py defines the post-flow independent acceptance promotion heading, not flow engine output
_INDEPENDENT_PROMOTION_MODULES = frozenset({Path("orchestration/slot_lifecycle.py")})


def test_no_comment_or_log_text_of_the_engine_claims_a_pull_request_is_ready_to_merge() -> None:
    root = Path(__file__).parents[1] / "src" / "sandbox_executor"
    assert list(root.rglob("*.py"))
    claims = [
        f"{path.relative_to(root)}: {text}"
        for path in sorted(root.rglob("*.py"))
        if path.relative_to(root) not in _INDEPENDENT_PROMOTION_MODULES
        for text in _texts(path)
        if _CLAIM.search(text)
    ]
    assert claims == []


def test_no_prompt_or_document_of_the_engine_claims_a_pull_request_is_ready_to_merge() -> None:
    root = Path(__file__).parents[3]
    documents = [
        *sorted((root / "holon-config" / "prompts").glob("*.md")),
        root / "README.md",
        root / ".agents" / "holon_flow.md",
    ]
    claim = re.compile(r"ready\s+for\s+maintainer|(leave|leaving)\s+the\s+PR\s+ready", re.IGNORECASE)

    claims = [
        f"{path.relative_to(root)}: {found.group(0)}"
        for path in documents
        for found in claim.finditer(path.read_text(encoding="utf-8").replace("\n  > ", " "))
    ]

    assert claims == []
