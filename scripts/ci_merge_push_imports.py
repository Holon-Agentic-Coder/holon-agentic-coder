# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import ast
import hashlib
import os
import posixpath
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from scripts.ci_bookkeeping_api import GateClient, blob_bytes

# why: a local file whose blob id matches saves an API read, so only the rest count against this budget.
MAX_BLOB_READS = 40


# why: src, scripts and tests files are imported by different paths, so a change matches every name it is importable by.
def module_names(path: str) -> tuple[str, ...]:
    parts = path[: -len(".py")].split("/") if path.endswith(".py") else path.split("/")
    if parts[-1:] == ["__init__"]:
        parts = parts[:-1]
    candidates = [parts[-1:]]
    for anchor, offset in (("src", 1), ("tests", 0)):
        if anchor in parts:
            candidates.append(parts[len(parts) - parts[::-1].index(anchor) - 1 + offset :])
    if parts[:1] == ["scripts"]:
        candidates.append(parts)
    return tuple(sorted({".".join(candidate) for candidate in candidates if candidate}))


def _from_modules(node: ast.ImportFrom, packages: Sequence[str]) -> list[str]:
    if node.level == 0:
        return [node.module or ""]
    resolved = []
    for package in packages:
        parts = package.split(".") if package else []
        if node.level - 1 <= len(parts):
            prefix = parts[: len(parts) - (node.level - 1)]
            resolved.append(".".join([*prefix, node.module] if node.module else prefix))
    return resolved


def imports_of(path: str, source: bytes) -> frozenset[str] | None:
    try:
        syntax = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    init = path.endswith("/__init__.py")
    packages = [name if init else name.rpartition(".")[0] for name in module_names(path)]
    names: set[str] = set()
    for node in ast.walk(syntax):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            for module in _from_modules(node, packages):
                names.add(module)
                names.update(f"{module}.{alias.name}" for alias in node.names)
    return frozenset(name.strip(".") for name in names if name.strip("."))


def _imports_any(imports: Iterable[str], names: Sequence[str]) -> bool:
    return any(i == n or n.startswith(f"{i}.") or i.startswith(f"{n}.") for i in imports for n in names)


def is_test_pair(first: str, second: str) -> bool:
    first_name, second_name = posixpath.basename(first), posixpath.basename(second)
    return first_name == f"test_{second_name}" or second_name == f"test_{first_name}"


def related_pair(
    pr: Sequence[str], base: Sequence[str], imports: Mapping[str, frozenset[str]]
) -> tuple[str, str] | None:
    for pr_path in pr:
        for base_path in base:
            if (
                is_test_pair(pr_path, base_path)
                or _imports_any(imports[pr_path], module_names(base_path))
                or _imports_any(imports[base_path], module_names(pr_path))
            ):
                return pr_path, base_path
    return None


@dataclass
class BlobReader:
    client: GateClient
    reads: int = 0

    def source(self, path: str, sha: str) -> bytes | None:
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                data = handle.read()
            if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == sha:
                return data
        if self.reads >= MAX_BLOB_READS:
            return None
        self.reads += 1
        return blob_bytes(self.client, sha)
