from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Mapping, Sequence

import pytest

from tests.test_ci_bookkeeping_wiring import WORKFLOWS, steps_of
from tests.test_workflow_triggers import parse_triggers

# why: read from ruleset 29140381 (main, required status checks) on 2026-12-10T12:37Z; changing it needs the maintainer.
RULESET_REQUIRED_CONTEXTS = (
    "hygiene (ubuntu-latest)",
    "unit (ubuntu-latest)",
    "unit (macos-latest, shard 1 of 2)",
    "unit (macos-latest, shard 2 of 2)",
    "integration (ubuntu-latest)",
    "build (ubuntu-latest)",
    "build (macos-latest)",
    "build",
    "Workspace survival (ubuntu-latest)",
    "ledger-invariants",
    "scan",
    "self-doc-behavior",
    "commit-trailers",
)
GATING_EVENTS = frozenset({"pull_request", "merge_group"})
MACOS_GATE = "macOS gate"

Value = str | int | bool
Leg = dict[str, Value]

JOB_KEY = re.compile(r"^  ([\w-]+):\s*$")
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}")
TOKEN = re.compile(
    r"\s*(?:(?P<text>'(?:[^']|'')*')|(?P<number>\d+)|(?P<op>&&|\|\||>|\(|\)|,)|(?P<name>[A-Za-z_][\w.-]*))"
)


def scalar(text: str) -> Value:
    value = re.sub(r"\s+#.*$", "", text).strip()
    if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return int(value) if value.isdigit() else value


def inline_list(text: str) -> list[Value]:
    value = re.sub(r"\s+#.*$", "", text).strip()
    if not (value.startswith("[") and value.endswith("]")):
        return [scalar(value)]
    return [scalar(item) for item in value[1:-1].split(",") if item.strip()]


def jobs_of(text: str) -> dict[str, list[str]]:
    jobs: dict[str, list[str]] = {}
    current: list[str] = []
    for line in text.partition("\njobs:\n")[2].splitlines():
        if match := JOB_KEY.match(line):
            current = jobs.setdefault(match.group(1), [])
        else:
            current.append(line)
    return jobs


def matrix_lines(job: Sequence[str]) -> list[str]:
    if "      matrix:" not in job:
        return []
    body = job[job.index("      matrix:") + 1 :]
    meaningful = [line for line in body if line.strip() and not line.lstrip().startswith("#")]
    return list(itertools.takewhile(lambda line: line.startswith("        "), meaningful))


def entry_list(lines: Iterable[str]) -> list[Leg]:
    entries: list[Leg] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("- "):
            entries.append({})
            stripped = stripped[2:]
        key, _, value = stripped.partition(":")
        entries[-1][key.strip()] = scalar(value)
    return entries


def parse_matrix(lines: Sequence[str]) -> tuple[dict[str, list[Value]], list[Leg], list[Leg]]:
    axes: dict[str, list[Value]] = {}
    blocks: dict[str, list[str]] = {"include": [], "exclude": []}
    block = ""
    for line in lines:
        if not line.startswith("         "):
            key, _, value = line.strip().partition(":")
            block = key if key in blocks else ""
            if not block:
                axes[key] = inline_list(value)
        elif block:
            blocks[block].append(line)
        else:
            raise AssertionError(f"unsupported matrix line: {line!r}")
    return axes, entry_list(blocks["include"]), entry_list(blocks["exclude"])


def apply_include(legs: list[Leg], entry: Leg, axes: Mapping[str, list[Value]]) -> None:
    targets = [leg for leg in legs if all(leg.get(key) == entry[key] for key in axes if key in entry)]
    for leg in targets:
        leg.update({key: value for key, value in entry.items() if key not in axes})
    if not targets:
        legs.append(dict(entry))


def expand_matrix(axes: Mapping[str, list[Value]], include: Sequence[Leg], exclude: Sequence[Leg]) -> list[Leg]:
    product = [dict(zip(axes, values, strict=True)) for values in itertools.product(*axes.values())] if axes else []
    legs = [leg for leg in product if not any(all(leg.get(key) == entry[key] for key in entry) for entry in exclude)]
    for entry in include:
        apply_include(legs, entry, axes)
    return legs


def truthy(value: Value) -> bool:
    return value not in (False, 0, "")


def tokens(source: str) -> list[str]:
    found: list[str] = []
    position = 0
    while source[position:].strip():
        match = TOKEN.match(source, position)
        if match is None:
            raise AssertionError(f"unsupported expression: {source!r}")
        found.append(match.group().strip())
        position = match.end()
    return found


class Expression:
    def __init__(self, source: str, leg: Mapping[str, Value]) -> None:
        self.tokens = tokens(source)
        self.leg = leg
        self.position = 0

    def evaluate(self) -> Value:
        value = self.either()
        if self.position != len(self.tokens):
            raise AssertionError(f"unsupported expression tail: {self.tokens[self.position :]}")
        return value

    def take(self, token: str) -> bool:
        found = self.position < len(self.tokens) and self.tokens[self.position] == token
        self.position += found
        return found

    def either(self) -> Value:
        value = self.both()
        while self.take("||"):
            right = self.both()
            value = value if truthy(value) else right
        return value

    def both(self) -> Value:
        value = self.greater()
        while self.take("&&"):
            right = self.greater()
            value = right if truthy(value) else value
        return value

    def greater(self) -> Value:
        value = self.operand()
        if self.take(">"):
            return int(value) > int(self.operand())
        return value

    def operand(self) -> Value:
        token = self.tokens[self.position]
        self.position += 1
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        if token.isdigit():
            return int(token)
        if token.startswith("matrix."):
            return self.leg[token.removeprefix("matrix.")]
        if token == "format" and self.take("("):
            return self.formatted()
        raise AssertionError(f"unsupported expression token: {token!r}")

    def formatted(self) -> str:
        template = str(self.either())
        arguments: list[Value] = []
        while self.take(","):
            arguments.append(self.either())
        if not self.take(")"):
            raise AssertionError("format() is not closed")
        return template.format(*arguments)


def rendered_per_leg(template: str, legs: Iterable[Mapping[str, Value]]) -> list[str]:
    return [
        EXPRESSION.sub(lambda match, leg=leg: str(Expression(match.group(1), leg).evaluate()), template) for leg in legs
    ]


def check_names(job_key: str, job: Sequence[str]) -> list[str]:
    names = [line.removeprefix("    name:").strip() for line in job if line.startswith("    name:")]
    name = str(scalar(names[0])) if names else job_key
    axes, include, exclude = parse_matrix(matrix_lines(job))
    legs = expand_matrix(axes, include, exclude)
    if not legs:
        return [name]
    if "matrix." in name:
        return rendered_per_leg(name, legs)
    return [f"{name} ({', '.join(str(leg[key]) for key in axes)})" for leg in legs]


def workflow_check_names(text: str) -> set[str]:
    return {name for key, job in jobs_of(text).items() for name in check_names(key, job)}


def gating_check_names() -> dict[str, set[str]]:
    workflows = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    texts = {path.name: path.read_text(encoding="utf-8") for path in workflows}
    return {
        name: workflow_check_names(text) for name, text in texts.items() if GATING_EVENTS & set(parse_triggers(text))
    }


def ambiguous_contexts(contexts: Iterable[str], names_by_workflow: Mapping[str, set[str]]) -> dict[str, list[str]]:
    found = {
        context: sorted(workflow for workflow, names in names_by_workflow.items() if context in names)
        for context in contexts
    }
    return {context: workflows for context, workflows in found.items() if len(workflows) != 1}


def test_the_derived_unit_and_build_names_match_the_required_ones() -> None:
    names = gating_check_names()

    assert names["test-unit.yml"] == {
        "unit (ubuntu-latest)",
        "unit (macos-latest, shard 1 of 2)",
        "unit (macos-latest, shard 2 of 2)",
        "unit-shard (ubuntu-latest, shard 1 of 3)",
        "unit-shard (ubuntu-latest, shard 2 of 3)",
        "unit-shard (ubuntu-latest, shard 3 of 3)",
        MACOS_GATE,
    }
    assert names["make.yml"] == {"build (ubuntu-latest)", "build (macos-latest)", MACOS_GATE}
    assert names["docker-build.yml"] == {"build"}
    assert names["test-stress.yml"] == {
        "Workspace survival (ubuntu-latest)",
        "Workspace survival shard (ubuntu-latest, shard 1 of 3)",
        "Workspace survival shard (ubuntu-latest, shard 2 of 3)",
        "Workspace survival shard (ubuntu-latest, shard 3 of 3)",
        "Hermetic canary guard (ubuntu-latest, shard 1 of 3)",
        "Hermetic canary guard (ubuntu-latest, shard 2 of 3)",
        "Hermetic canary guard (ubuntu-latest, shard 3 of 3)",
    }


# why: the review reads a skipped step "Run unit tests" in the green check "unit (ubuntu-latest)" as "no test ran here".
def test_the_ubuntu_unit_check_shows_a_skipped_unit_test_step_only_when_every_shard_was_skipped() -> None:
    jobs = jobs_of((WORKFLOWS / "test-unit.yml").read_text(encoding="utf-8"))
    roll_up_steps = [step for step in steps_of("test-unit.yml", "unit-ubuntu") if step.name == "Run unit tests"]

    assert [key for key, job in jobs.items() if "unit (ubuntu-latest)" in check_names(key, job)] == ["unit-ubuntu"]
    assert [line for line in jobs["unit-ubuntu"] if line.startswith("    if:")] == ["    if: ${{ always() }}"]
    assert [step.condition for step in roll_up_steps] == ["${{ always() && steps.rollup.outputs.skip != 'true' }}"]
    assert [name for name in check_names("unit-shard", jobs["unit-shard"]) if name.startswith("unit (ubuntu")] == []


def test_the_required_survival_check_is_the_roll_up_job_that_always_runs() -> None:
    jobs = jobs_of((WORKFLOWS / "test-stress.yml").read_text(encoding="utf-8"))
    named_like_the_check = [
        key
        for key, job in jobs.items()
        if any(name.startswith("Workspace survival (") for name in check_names(key, job))
    ]

    assert named_like_the_check == ["workspace-survival"]
    assert check_names("workspace-survival", jobs["workspace-survival"]) == ["Workspace survival (ubuntu-latest)"]
    assert [line for line in jobs["workspace-survival"] if line.startswith("    if:")] == ["    if: ${{ always() }}"]


def test_each_required_context_comes_from_exactly_one_gating_workflow() -> None:
    assert ambiguous_contexts(RULESET_REQUIRED_CONTEXTS, gating_check_names()) == {}


def test_a_shared_job_name_would_fail_if_it_were_required_again() -> None:
    names = gating_check_names()

    assert MACOS_GATE not in RULESET_REQUIRED_CONTEXTS
    assert ambiguous_contexts([*RULESET_REQUIRED_CONTEXTS, MACOS_GATE], names) == {
        MACOS_GATE: ["make.yml", "test-unit.yml"]
    }
    assert ambiguous_contexts(["no such check"], names) == {"no such check": []}


def test_workflows_off_the_pull_request_and_merge_queue_events_are_not_gating() -> None:
    names = gating_check_names()

    assert "build-images.yml" not in names
    assert "ci-durations.yml" not in names


def test_an_include_entry_extends_every_matching_leg() -> None:
    legs = expand_matrix({"os": ["a", "b"]}, [{"os": "b", "extra": 1}], [])

    assert legs == [{"os": "a"}, {"os": "b", "extra": 1}]


def test_an_include_entry_that_would_overwrite_an_axis_becomes_a_new_leg() -> None:
    legs = expand_matrix({"os": ["a"]}, [{"os": "c", "extra": 2}], [])

    assert legs == [{"os": "a"}, {"os": "c", "extra": 2}]


def test_an_exclude_entry_removes_every_matching_leg() -> None:
    legs = expand_matrix({"os": ["a", "b"], "shard": [1, 2]}, [], [{"os": "a", "shard": 2}])

    assert legs == [{"os": "a", "shard": 1}, {"os": "b", "shard": 1}, {"os": "b", "shard": 2}]


def test_matrix_blocks_are_read_with_comments_skipped() -> None:
    lines = [
        "      matrix:",
        "        os: [x, 'y']",
        "        # a comment",
        "        include:",
        "          - os: x",
        '            label: "one" # trailing',
    ]

    assert parse_matrix(matrix_lines(lines)) == ({"os": ["x", "y"]}, [{"os": "x", "label": "one"}], [])


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("j (${{ matrix.os }})", "j (b)"),
        ("j${{ matrix.n > 1 && format(', {0}', matrix.os) || '' }}", "j, b"),
        ("j${{ matrix.n > 2 && format(', {0}', matrix.os) || '' }}", "j"),
    ],
)
def test_name_templates_render_like_github(template: str, expected: str) -> None:
    assert rendered_per_leg(template, [{"os": "b", "n": 2}]) == [expected]


@pytest.mark.parametrize("template", ["${{ matrix.os == 'b' }}", "${{ toJSON(matrix) }}", "${{ github.ref }}"])
def test_an_unsupported_expression_fails_loudly(template: str) -> None:
    with pytest.raises(AssertionError, match="unsupported"):
        rendered_per_leg(template, [{"os": "b"}])


def test_a_job_without_a_matrix_is_named_by_its_key_or_name() -> None:
    assert check_names("scan", ["    runs-on: ubuntu-latest"]) == ["scan"]
    assert check_names("x", ["    name: Pretty", "    runs-on: ubuntu-latest"]) == ["Pretty"]
