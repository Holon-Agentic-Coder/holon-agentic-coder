from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
REQUIRED_SOURCE_ROOTS = ("apps/sandbox-executor/src", "scripts")
OPTIONAL_SOURCE_ROOTS = ("integration_test",)


def missing_return_annotations_in_source(source: str, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    missing = [
        (node.lineno, node.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns is None
    ]
    return [f"{label}:{lineno}:{name}" for lineno, name in sorted(missing)]


def iter_target_python_files(repo_root: Path) -> list[Path]:
    roots: list[Path] = []
    for rel_root in REQUIRED_SOURCE_ROOTS:
        root = repo_root / rel_root
        assert root.is_dir(), f"Required source root does not exist: {rel_root}"
        roots.append(root)
    for rel_root in OPTIONAL_SOURCE_ROOTS:
        root = repo_root / rel_root
        if root.is_dir():
            roots.append(root)

    files: list[Path] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" not in path.parts:
                files.append(path)
    return files


def test_non_test_python_functions_have_return_annotations() -> None:
    target_files = iter_target_python_files(REPO_ROOT)
    assert target_files, "Expected at least one non-test Python source file"

    missing: list[str] = []
    for path in target_files:
        label = path.relative_to(REPO_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        missing.extend(missing_return_annotations_in_source(source, label))

    assert missing == [], "Functions missing explicit return-type annotations:\n" + "\n".join(missing)


def test_missing_return_annotations_helper_detects_untyped_functions() -> None:
    sample = "\n".join(
        [
            "def typed_sync(x: int) -> int:",
            "    return x",
            "",
            "def untyped_sync(x: int):",
            "    def untyped_nested():",
            "        return x",
            "    return untyped_nested()",
            "",
            "async def typed_async() -> None:",
            "    return None",
            "",
            "async def untyped_async():",
            "    return None",
            "",
            "class Sample:",
            "    def typed_method(self) -> str:",
            "        return 'ok'",
            "",
            "    def untyped_method(self):",
            "        return 'bad'",
        ]
    )

    assert missing_return_annotations_in_source(sample, "sample.py") == [
        "sample.py:4:untyped_sync",
        "sample.py:5:untyped_nested",
        "sample.py:12:untyped_async",
        "sample.py:19:untyped_method",
    ]
