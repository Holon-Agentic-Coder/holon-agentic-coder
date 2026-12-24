from __future__ import annotations

import ast
import itertools
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sandbox_executor.runners import RUNNER_SPECS

_PACKAGE = "sandbox_executor"
_PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / _PACKAGE
_VARIANTS_MODULE = "agent_runner_variants.py"
_AGENT_SUFFIX = "-agent"
_CREDENTIAL_KIND = "credential_kind"
_CAPABILITIES_MODULE = "agent_capabilities"
_OPTION_PREFIX = "-"
_AFFIX_METHODS = frozenset({"startswith", "endswith"})
_OPERATOR_COMPARISONS = frozenset({"eq", "ne", "contains"})
_DUNDER_COMPARISONS = frozenset({"__eq__", "__ne__", "__contains__"})
_RECEIVER_PARAMETERS = frozenset({"self", "cls"})
_BRANCH_OPERATORS = (ast.Eq, ast.NotEq, ast.In, ast.NotIn, ast.Is, ast.IsNot)
# why: agy is the antigravity binary name; it is pinned so the rule does not depend on what the specs declare.
_COMMAND_NAMES = {"agy", *(name for spec in RUNNER_SPECS.values() for name in spec.turn_command_names)}
_RUNNER_IDS = frozenset({*RUNNER_SPECS, *(agent_id + _AGENT_SUFFIX for agent_id in RUNNER_SPECS), *_COMMAND_NAMES})


@dataclass
class ModuleFacts:
    runner_constants: set[str] = field(default_factory=set)
    operator_callables: set[str] = field(default_factory=set)
    operator_modules: set[str] = field(default_factory=set)
    package_callables: dict[str, str] = field(default_factory=dict)
    package_modules: set[str] = field(default_factory=set)
    dotted_constants: frozenset[str] = frozenset()
    compared_parameters: Mapping[str, set[int | str]] = field(default_factory=dict)
    credential_kinds: frozenset[int] = frozenset()


Rule = Callable[[ast.AST, ModuleFacts], str | None]


def _module_name(label: str) -> str:
    dotted = ".".join(Path(label).with_suffix("").parts)
    return f"{_PACKAGE}.{dotted}".removesuffix(".__init__")


def _binds_capabilities(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom) and node.module == _PACKAGE:
        return any((alias.asname or alias.name) == _CAPABILITIES_MODULE for alias in node.names)
    target = f"{_PACKAGE}.{_CAPABILITIES_MODULE}"
    return isinstance(node, ast.Import) and any(alias.name == target for alias in node.names)


def _rebinds_credential_kind(function: ast.AST) -> bool:
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and node.id == _CREDENTIAL_KIND and not isinstance(node.ctx, ast.Load):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == _CREDENTIAL_KIND:
            return True
    return False


def _credential_kind_parameter_reads(function: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[int]:
    arguments = function.args
    parameters = {arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)}
    if _CREDENTIAL_KIND not in parameters or _rebinds_credential_kind(function):
        return
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and node.id == _CREDENTIAL_KIND:
            yield id(node)


def _is_capability_accessor(node: ast.AST) -> bool:
    func = node.func if isinstance(node, ast.Call) else None
    is_attribute = isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
    return is_attribute and func.attr == _CREDENTIAL_KIND and func.value.id == _CAPABILITIES_MODULE


def _credential_kind_operands(tree: ast.Module) -> frozenset[int]:
    operands: set[int] = set()
    if any(map(_binds_capabilities, ast.walk(tree))):
        operands.update(id(node) for node in ast.walk(tree) if _is_capability_accessor(node))
    for function in (node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
        operands.update(_credential_kind_parameter_reads(function))
    return frozenset(operands)


def _branch_pairs(node: ast.AST) -> Iterator[tuple[ast.expr, ast.expr]]:
    if not isinstance(node, ast.Compare):
        return
    operands = itertools.pairwise([node.left, *node.comparators])
    for op, (left, right) in zip(node.ops, operands, strict=True):
        if isinstance(op, _BRANCH_OPERATORS):
            yield left, right
            yield right, left


def _all_statements(tree: ast.Module) -> Iterator[ast.stmt]:
    return (node for node in ast.walk(tree) if isinstance(node, ast.stmt))


def _own_runner_constants(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for stmt in _all_statements(tree):
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [getattr(stmt, "target", None)]
        value = getattr(stmt, "value", None)
        if (
            isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and isinstance(value, ast.Constant)
            and value.value in _RUNNER_IDS
        ):
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


def _constant_bindings(stmt: ast.stmt, known: Mapping[str, set[str]], own: set[str]) -> set[str]:
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [getattr(stmt, "target", None)]
    value = getattr(stmt, "value", None)
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and isinstance(value, ast.Name) and value.id in own:
        return {target.id for target in targets if isinstance(target, ast.Name)}
    if isinstance(stmt, ast.ImportFrom) and stmt.module in known:
        source = known[stmt.module]
        return {alias.asname or alias.name for alias in stmt.names if alias.name in source}
    return set()


def _runner_constants(trees: Mapping[str, ast.Module]) -> dict[str, set[str]]:
    by_module = {_module_name(label): _own_runner_constants(tree) for label, tree in trees.items()}
    changed = True
    while changed:
        changed = False
        for label, tree in trees.items():
            own = by_module[_module_name(label)]
            statements = _all_statements(tree)
            found = set().union(*(_constant_bindings(stmt, by_module, own) for stmt in statements))
            changed = changed or not found <= own
            own |= found
    return {label: by_module[_module_name(label)] for label in trees}


def _bind_import(node: ast.AST, facts: ModuleFacts) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            bound = alias.asname or alias.name
            facts.operator_modules.update({bound} if alias.name == "operator" else set())
            facts.package_modules.update({bound} if alias.name.startswith(f"{_PACKAGE}.") and alias.asname else set())
    elif isinstance(node, ast.ImportFrom) and node.module == "operator":
        facts.operator_callables.update(a.asname or a.name for a in node.names if a.name in _OPERATOR_COMPARISONS)
    elif isinstance(node, ast.ImportFrom) and node.module == _PACKAGE:
        facts.package_modules.update(alias.asname or alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith(f"{_PACKAGE}."):
        facts.package_callables.update({alias.asname or alias.name: alias.name for alias in node.names})


def _module_facts(tree: ast.Module, facts: ModuleFacts) -> ModuleFacts:
    for node in ast.walk(tree):
        _bind_import(node, facts)
    defined = (stmt.name for stmt in tree.body if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)))
    facts.package_callables.update({name: name for name in defined})
    return facts


def _parameter_keys(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, int | str]:
    positional = [arg.arg for arg in (*function.args.posonlyargs, *function.args.args)]
    positional = positional[1:] if positional and positional[0] in _RECEIVER_PARAMETERS else positional
    keywords: dict[str, int | str] = {arg.arg: arg.arg for arg in function.args.kwonlyargs}
    return keywords | {name: index for index, name in enumerate(positional)}


def _compared_names(function: ast.AST, credential_kinds: frozenset[int]) -> Iterator[str]:
    for node in ast.walk(function):
        for operand, other in _branch_pairs(node):
            if isinstance(operand, ast.Name) and id(other) not in credential_kinds:
                yield operand.id
        func = node.func if isinstance(node, ast.Call) else None
        if isinstance(func, ast.Attribute) and func.attr in _AFFIX_METHODS and isinstance(func.value, ast.Name):
            yield func.value.id


def _compared_parameters(
    trees: Mapping[str, ast.Module], credential_kinds: Mapping[str, frozenset[int]]
) -> dict[str, set[int | str]]:
    compared: dict[str, set[int | str]] = {}
    for label, tree in trees.items():
        for function in (node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            keys = _parameter_keys(function)
            for name in set(_compared_names(function, credential_kinds[label])) & keys.keys():
                compared.setdefault(function.name, set()).update({keys[name], name})
    return compared


def _package_facts(trees: Mapping[str, ast.Module]) -> dict[str, ModuleFacts]:
    constants = _runner_constants(trees)
    kinds = {label: _credential_kind_operands(tree) for label, tree in trees.items()}
    dotted, compared = frozenset().union(*constants.values()), _compared_parameters(trees, kinds)
    return {
        label: _module_facts(
            tree,
            ModuleFacts(
                constants[label], dotted_constants=dotted, compared_parameters=compared, credential_kinds=kinds[label]
            ),
        )
        for label, tree in trees.items()
    }


def _names_runner_id(node: ast.AST | None, facts: ModuleFacts) -> bool:
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_names_runner_id(element, facts) for element in node.elts)
    if isinstance(node, ast.Name):
        return node.id in facts.runner_constants
    if isinstance(node, ast.Attribute):
        return node.attr in facts.dotted_constants
    return isinstance(node, ast.Constant) and node.value in _RUNNER_IDS


def _comparison_finding(node: ast.AST, facts: ModuleFacts) -> str | None:
    for operand, other in _branch_pairs(node):
        if _names_runner_id(operand, facts) and id(other) not in facts.credential_kinds:
            return "comparison"
    return None


def _affix_finding(node: ast.AST, facts: ModuleFacts) -> str | None:
    func = node.func if isinstance(node, ast.Call) else None
    is_affix = isinstance(node, ast.Call) and isinstance(func, ast.Attribute) and func.attr in _AFFIX_METHODS
    return "affix" if is_affix and any(_names_runner_id(arg, facts) for arg in node.args) else None


def _match_finding(node: ast.AST, facts: ModuleFacts) -> str | None:
    return "match" if isinstance(node, ast.MatchValue) and _names_runner_id(node.value, facts) else None


def _is_operator_comparison(func: ast.expr, module: ModuleFacts) -> bool:
    if isinstance(func, ast.Name):
        return func.id in module.operator_callables
    is_module_attribute = isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
    return is_module_attribute and func.value.id in module.operator_modules and func.attr in _OPERATOR_COMPARISONS


def _package_callee(func: ast.expr, module: ModuleFacts) -> str | None:
    if isinstance(func, ast.Name):
        return module.package_callables.get(func.id)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in module.package_modules:
        return func.attr
    return None


def _compared_runner_arguments(call: ast.Call, facts: ModuleFacts) -> list[ast.expr]:
    func = call.func
    if _is_operator_comparison(func, facts):
        return list(call.args)
    if isinstance(func, ast.Attribute) and func.attr in _DUNDER_COMPARISONS:
        return [func.value, *call.args]
    callee = _package_callee(func, facts)
    compared = facts.compared_parameters.get(callee or "", set())
    keyed: list[tuple[int | str | None, ast.expr]] = [*enumerate(call.args), *((k.arg, k.value) for k in call.keywords)]
    return [value for key, value in keyed if key in compared]


def _helper_finding(node: ast.AST, facts: ModuleFacts) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    compared = _compared_runner_arguments(node, facts)
    return "helper" if any(_names_runner_id(argument, facts) for argument in compared) else None


def _is_option(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr):
        return bool(node.values) and _is_option(node.values[0])
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(_OPTION_PREFIX)


def _collection_finding(node: ast.AST, facts: ModuleFacts) -> str | None:
    if not isinstance(node, (ast.Set, ast.List, ast.Tuple)) or any(map(_is_option, node.elts)):
        return None
    return "collection" if _names_runner_id(node, facts) else None


def _dict_finding(node: ast.AST, facts: ModuleFacts) -> str | None:
    if isinstance(node, ast.Dict):
        return "dict" if any(_names_runner_id(key, facts) for key in node.keys) else None
    is_dict_call = isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict"
    return "dict" if is_dict_call and any(keyword.arg in _RUNNER_IDS for keyword in node.keywords) else None


def _subscript_assignment_finding(node: ast.AST, facts: ModuleFacts) -> str | None:
    targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
    keyed = [target.slice for target in targets if isinstance(target, ast.Subscript)]
    is_assignment = isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign))
    return "subscript-assignment" if is_assignment and any(_names_runner_id(key, facts) for key in keyed) else None


_BRANCH_RULES: tuple[Rule, ...] = (_comparison_finding, _affix_finding, _match_finding, _helper_finding)
_TABLE_RULES: tuple[Rule, ...] = (_collection_finding, _dict_finding, _subscript_assignment_finding)


def _rules_for(label: str) -> tuple[Rule, ...]:
    return _BRANCH_RULES if label == _VARIANTS_MODULE else (*_BRANCH_RULES, *_TABLE_RULES)


def _find_dispatch(sources: Mapping[str, str]) -> list[str]:
    trees = {label: ast.parse(source, filename=label) for label, source in sources.items()}
    facts = _package_facts(trees)
    return [
        f"{label}:{node.lineno}:{finding}"
        for label, tree in trees.items()
        if Path(label).parts[0] != "runners"
        for node in ast.walk(tree)
        for rule in _rules_for(label)
        if (finding := rule(node, facts[label]))
    ]


def _package_sources() -> dict[str, str]:
    return {
        path.relative_to(_PACKAGE_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(_PACKAGE_ROOT.rglob("*.py"))
    }


def test_no_literal_runner_id_switches_outside_runners() -> None:
    violations = _find_dispatch(_package_sources())
    assert violations == [], f"Runner-ID dispatch found outside runners/: {violations}"


_CLAUDE = 'CLAUDE = "claude"'
_FROM_M0 = "from sandbox_executor.m0 import"
_IMPORT_M0 = "from sandbox_executor import m0\n"
_IMPORT_CAPABILITIES = "from sandbox_executor import agent_capabilities\n"
_IS_KIND_CLAUDE = 'if credential_kind == "claude": pass'
_CLASS_CONSTANT = 'class Ids:\n    CLAUDE = "claude"\n    def check(self, agent):\n        return agent == self.CLAUDE'
_HELPERS = "def same(agent, wanted):\n    return agent == wanted\ndef echo(agent):\n    return agent"


@pytest.mark.parametrize(
    ("rule", "sources"),
    [
        ("comparison", ('if whatever == "claude": pass',)),
        ("comparison", ('if norm_agent_id != "pi": pass',)),
        ("comparison", ('if agent in ("claude", "codex"): pass',)),
        ("comparison", ('if agent not in ("codex-agent",): pass',)),
        ("comparison", ('if runner is "agy": pass',)),
        ("comparison", (f"{_CLAUDE}\nif agent == CLAUDE: pass",)),
        ("comparison", (_CLAUDE, f"{_FROM_M0} CLAUDE\nif agent == CLAUDE: pass")),
        ("comparison", (f"{_CLAUDE}\nKIND = CLAUDE\nif agent == KIND: pass",)),
        ("comparison", (_CLAUDE, f"{_FROM_M0} CLAUDE as KIND\nif agent == KIND: pass")),
        ("comparison", (_CLAUDE, f"{_IMPORT_M0}if agent == m0.CLAUDE: pass")),
        ("comparison", (f"{_CLAUDE}\nKIND: str = CLAUDE\nif agent == KIND: pass",)),
        ("comparison", (_CLASS_CONSTANT,)),
        ("comparison", ('def f(agent):\n    wanted = "claude"\n    return agent == wanted',)),
        ("comparison", ('if ready:\n    WANTED = "codex"\nif agent == WANTED: pass',)),
        ("comparison", ('try:\n    WANTED = "pi"\nexcept ImportError:\n    pass\nif agent == WANTED: pass',)),
        ("comparison", (f"credential_kind = normalize_agent_id(agent_id)\n{_IS_KIND_CLAUDE}",)),
        ("comparison", (f"def f(agent_id):\n    credential_kind = agent_id\n    {_IS_KIND_CLAUDE}",)),
        ("comparison", (f"def f(credential_kind):\n    credential_kind = agent\n    {_IS_KIND_CLAUDE}",)),
        ("comparison", ('def credential_kind(a):\n    return a\nif credential_kind(agent_id) == "claude": pass',)),
        ("comparison", ('if helpers.credential_kind(agent_id) == "claude": pass',)),
        ("collection", ('NAMES = frozenset({"claude", "opencode"})\nif name in NAMES: pass',)),
        ("affix", ('if agent.startswith("codex"): pass',)),
        ("affix", ('if agent.endswith(("pi", "opencode")): pass',)),
        ("match", ('match agent:\n    case "claude":\n        pass',)),
        ("match", (_CLAUDE, f"{_IMPORT_M0}match agent:\n    case m0.CLAUDE:\n        pass")),
        ("match", ('match agent:\n    case "pi" | "codex":\n        pass',)),
        ("helper", ('import operator\nif operator.eq(agent, "claude"): pass',)),
        ("helper", ('import operator\nif operator.ne(agent, "codex"): pass',)),
        ("helper", ('import operator as op\nif op.contains(names, "pi"): pass',)),
        ("helper", ('from operator import eq\nif eq(agent, "claude"): pass',)),
        ("helper", ('if agent.__eq__("claude"): pass',)),
        ("helper", (_HELPERS, f'{_FROM_M0} same\nif same(agent, "claude"): pass')),
        ("helper", (_HELPERS, f'{_IMPORT_M0}if m0.same(agent, wanted="codex"): pass')),
        ("collection", ('WRAPPED = {"codex"}',)),
        ("collection", ('IDS = ["pi"]',)),
        ("collection", ('IDS = ("antigravity",)',)),
        ("collection", ('IDS = frozenset(["claude"])',)),
        ("dict", ('TABLE = {"codex": 1}',)),
        ("dict", ("TABLE = dict(codex=1)",)),
        ("subscript-assignment", ('table["claude"] = 1',)),
    ],
)
def test_detector_flags_every_runner_id_dispatch_form(rule: str, sources: tuple[str, ...]) -> None:
    assert rule in {
        finding.rsplit(":", 1)[1]
        for finding in _find_dispatch({f"m{index}.py": source for index, source in enumerate(sources)})
    }


@pytest.mark.parametrize(
    "sources",
    [
        (f'{_IMPORT_CAPABILITIES}if agent_capabilities.credential_kind(agent_id) == "claude": pass',),
        ('CLAUDE_KIND = "claude"\ndef pin(env, credential_kind):\n    if credential_kind != CLAUDE_KIND: pass',),
        ('subprocess.run(["codex", "exec", "--json"])',),
        ('cmd = ("claude", f"--model={model}", prompt)',),
        ('TOOLS = {"read", "grep"}',),
        ('if norm in ("local", "local-model"): pass',),
        (_HELPERS, f'{_FROM_M0} echo\necho("claude")'),
        (f'{_CLAUDE}\nagent = data.get("agent", CLAUDE)',),
        (f"{_CLAUDE}\nprint(CLAUDE)",),
        ("if agent_capabilities.supports_local_llm(agent_id): pass",),
    ],
)
def test_detector_allows_every_exempt_form(sources: tuple[str, ...]) -> None:
    assert _find_dispatch({f"m{index}.py": source for index, source in enumerate(sources)}) == []


def test_variants_module_may_hold_runner_tables_but_not_comparisons() -> None:
    assert _find_dispatch({_VARIANTS_MODULE: 'TABLE = {"codex": 1}'}) == []
    assert _find_dispatch({_VARIANTS_MODULE: 'if agent == "codex": pass'}) != []


def test_runners_package_is_scanned_for_facts_but_not_for_findings() -> None:
    assert _find_dispatch({"runners/claude.py": f"{_CLAUDE}\nif agent == CLAUDE: pass"}) == []
