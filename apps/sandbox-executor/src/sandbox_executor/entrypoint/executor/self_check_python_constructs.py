from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Iterator

from sandbox_executor.entrypoint.executor.self_check_base_tests import CODE_FILE_SUFFIX, readable_text
from sandbox_executor.entrypoint.executor.self_check_constructs import (
    BROAD_HANDLER,
    ENVIRONMENT_READ,
    FORBIDDEN_CONSTRUCT_CHECK,
    FORBIDDEN_TOKENS,
    SLEEPING_CALL,
    AddedLine,
    ForbiddenToken,
    SelfCheckHit,
    forbidden_construct_hits,
    is_shell_script,
    shell_sleep_hits,
)

QualifiedName = tuple[str, ...]
SpelledConstruct = tuple[int, str, str]
NameTarget = tuple[QualifiedName, str]

QUALIFIED_NAMES_BY_CLASS: dict[str, tuple[QualifiedName, ...]] = {
    SLEEPING_CALL: (("time", "sleep"), ("asyncio", "sleep")),
    ENVIRONMENT_READ: (("os", "environ"), ("os", "environb"), ("os", "getenv")),
}
BROAD_EXCEPTION_NAMES: frozenset[QualifiedName] = frozenset(
    {("Exception",), ("BaseException",), ("builtins", "Exception"), ("builtins", "BaseException")}
)
TREE_CLASSES = frozenset({*QUALIFIED_NAMES_BY_CLASS, BROAD_HANDLER})
HANDLER_KEYWORD = "except"
UNCHECKED_DETAIL = "unchecked: the file does not parse, line tokens only"


def import_bindings(tree: ast.AST) -> dict[str, QualifiedName]:
    bindings: dict[str, QualifiedName] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = tuple(alias.name.split("."))
                bindings[alias.asname or parts[0]] = parts if alias.asname else parts[:1]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            module_parts = tuple(node.module.split("."))
            bindings.update({alias.asname or alias.name: (*module_parts, alias.name) for alias in node.names})
    return bindings


def qualified_name(node: ast.AST, bindings: dict[str, QualifiedName]) -> QualifiedName | None:
    attributes: list[str] = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return (*bindings.get(node.id, (node.id,)), *reversed(attributes))


def outermost_name_chains(tree: ast.AST) -> Iterator[ast.Name | ast.Attribute]:
    inner_links = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for node in ast.walk(tree):
        is_chain = isinstance(node, (ast.Name, ast.Attribute)) and id(node) not in inner_links
        if is_chain and not isinstance(node.ctx, ast.Store):
            yield node


def name_targets(tokens: Iterable[ForbiddenToken]) -> list[NameTarget]:
    selected = {token.literal for token in tokens}
    targets: list[NameTarget] = []
    for construct, names in QUALIFIED_NAMES_BY_CLASS.items():
        # why: a token selected by its quoted literal alone keeps the tree check to that name, not its whole class.
        whole_class = {token.literal for token in FORBIDDEN_TOKENS if token.token_class == construct} <= selected
        targets.extend((name, construct) for name in names if whole_class or ".".join(name) in selected)
    return targets


def name_spellings(
    tree: ast.AST, bindings: dict[str, QualifiedName], targets: list[NameTarget]
) -> Iterator[SpelledConstruct]:
    for node in outermost_name_chains(tree):
        resolved = qualified_name(node, bindings) or ()
        for name, construct in targets:
            if resolved[: len(name)] == name:
                yield node.lineno, construct, ".".join(name)


def broad_handler_spellings(
    handler: ast.ExceptHandler, bindings: dict[str, QualifiedName]
) -> Iterator[tuple[int, str]]:
    if handler.type is None:
        yield handler.lineno, f"{HANDLER_KEYWORD}:"
        return
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    for node in caught:
        name = qualified_name(node, bindings)
        if name is not None and name in BROAD_EXCEPTION_NAMES:
            yield node.lineno, f"{HANDLER_KEYWORD} {name[-1]}"


def handler_spellings(tree: ast.AST, bindings: dict[str, QualifiedName]) -> Iterator[SpelledConstruct]:
    handlers = (node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler))
    for handler in handlers:
        for line, spelling in broad_handler_spellings(handler, bindings):
            yield line, BROAD_HANDLER, spelling


def tree_construct_hits(
    path: str, tree: ast.AST, tokens: list[ForbiddenToken], added_numbers: set[int]
) -> list[SelfCheckHit]:
    bindings = import_bindings(tree)
    handlers_selected = any(token.token_class == BROAD_HANDLER for token in tokens)
    handlers = handler_spellings(tree, bindings) if handlers_selected else iter(())
    return [
        SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, f"{path}:{line}", f"{construct} `{spelling}`")
        for line, construct, spelling in (*name_spellings(tree, bindings, name_targets(tokens)), *handlers)
        if line in added_numbers
    ]


def _unparsed_file_hits(
    path: str, tokens: list[ForbiddenToken], file_lines: list[AddedLine], error_line: int | None
) -> list[SelfCheckHit]:
    hits = forbidden_construct_hits(tokens, file_lines)
    # why: a parse error on a line the token check reported is that construct itself, so nothing is left unchecked.
    if f"{path}:{error_line}" in {hit.location for hit in hits}:
        return hits
    return [*hits, SelfCheckHit(FORBIDDEN_CONSTRUCT_CHECK, path, UNCHECKED_DETAIL)]


def python_file_hits(
    repo_dir: str, path: str, tokens: list[ForbiddenToken], file_lines: list[AddedLine]
) -> list[SelfCheckHit]:
    if TREE_CLASSES.isdisjoint(token.token_class for token in tokens):
        return forbidden_construct_hits(tokens, file_lines)
    try:
        tree = ast.parse(readable_text(repo_dir, path))
    except (SyntaxError, ValueError) as error:
        # why: a file that does not parse keeps the line-token check and is reported, so a miss is never silent.
        return _unparsed_file_hits(path, tokens, file_lines, getattr(error, "lineno", None))
    line_tokens = [token for token in tokens if token.token_class not in TREE_CLASSES]
    added_numbers = {number for _path, number, _text in file_lines}
    return [
        *forbidden_construct_hits(line_tokens, file_lines),
        *tree_construct_hits(path, tree, tokens, added_numbers),
    ]


def _lines_by_path(added_lines: Iterable[AddedLine]) -> dict[str, list[AddedLine]]:
    grouped: dict[str, list[AddedLine]] = defaultdict(list)
    for added_line in added_lines:
        grouped[added_line[0]].append(added_line)
    return grouped


def construct_hits(
    repo_dir: str, tokens: Iterable[ForbiddenToken], added_lines: Iterable[AddedLine]
) -> list[SelfCheckHit]:
    selected_tokens = list(tokens)
    hits: list[SelfCheckHit] = []
    sleeping_selected = any(token.token_class == SLEEPING_CALL for token in selected_tokens)
    for path, file_lines in sorted(_lines_by_path(added_lines).items()):
        if path.endswith(CODE_FILE_SUFFIX):
            hits.extend(python_file_hits(repo_dir, path, selected_tokens, file_lines))
            continue
        hits.extend(forbidden_construct_hits(selected_tokens, file_lines))
        if sleeping_selected and is_shell_script(repo_dir, path):
            hits.extend(shell_sleep_hits(file_lines))
    return hits
