from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.github.ci_failure_detail import _red_shard_jobs, failure_detail
from sandbox_executor.flow.github.ci_head_checks import _run_gh
from sandbox_executor.flow.review.ci_failure_routing import FailedRun
from sandbox_executor.flow.review.main_baseline_guard import (
    _STEP_HEADER_END,
    BaselineSeams,
    _pr_paths,
    _steps,
    _target_head,
    _tracked_paths,
)
from sandbox_executor.git import run_git
from sandbox_executor.intent_prototype_imports import ModuleIndex, build_module_index, import_bindings, parse_source

_READ_TRIES = 2
_TEST_RESULT = "the test result"
_BRANCH_CHANGES = "the changes of the branch"
_JOB_WORKFLOW = "the workflow of the job"
_GATE_OUTPUT = "the gate output"
_SECOND_RUN = "a second run of the job"

_WORKFLOW_PATH = re.compile(r"\.github/workflows/[^/]+\.ya?ml")
_GATE_OWN_PATH = re.compile(
    r"scripts/ci_timing_[^/]*\.py|scripts/check_ci_runtime_budget\.py|\.github/actions/ci-timing-gate/.+"
)
_GATE_COMMANDS = ("scripts/ci_timing_gate.py", "scripts/check_ci_runtime_budget.py")
_ERROR_LINE = re.compile(r"(?:::error::|##\[error\])(.*)")
_SECONDS = r"(\d+(?:\.\d+)?)"
_TIME_JUDGED = rf"(?:job took|suite test time was|summed test time was) {_SECONDS} s"
_RELATIVE_BREACH = re.compile(
    rf"Timing regression: {_TIME_JUDGED} against a baseline median of {_SECONDS} s over \d+ main runs "
    rf"\(tolerance {_SECONDS}%, minimum delta {_SECONDS} s\)"
)
_CEILING_BREACH = re.compile(rf"{_TIME_JUDGED}, above the {_SECONDS} s ceiling", re.IGNORECASE)
_BUDGET_BREACH = re.compile(rf"CI runtime budget exceeded: {_SECONDS}s > {_SECONDS}s")
_NAMED_TEST_CLASS = re.compile(r"`([^`\s:]+)::")
_JOB_KEY = re.compile(r"( +)([A-Za-z_][\w-]*):\s*(?:#.*)?")
_JOB_PROPERTY = re.compile(r"( +)([A-Za-z_][\w-]*):(?:\s+(.*))?")
_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")
_PLAIN_OR_QUOTED = re.compile(r"\"([^\"\\]+)\"|'([^']+)'|([^\s\"'|>&*!%@`#\[{][^#]*?)(?:\s+#.*)?")
_PYTHON_PATH = re.compile(r"[\w./-]+\.py\b")
_RUNS_PYTEST = re.compile(r"\bpytest\b")


class _UnreadableError(Exception):
    pass


@dataclass(frozen=True)
class _BranchChanges:
    changed: frozenset[str]
    tracked: frozenset[str]


@dataclass(frozen=True)
class _GateOutput:
    seconds: float
    limit: float
    test_classes: frozenset[str]


@dataclass(frozen=True)
class _JobBlock:
    text: str
    shown_name: re.Pattern[str]


@dataclass(frozen=True)
class _TimedJob:
    check: str
    job: str
    run_id: str
    untouched: bool
    newest: _GateOutput | None = None
    earlier: _GateOutput | None = None


def _branch_changes(context: FlowContext, head: str) -> _BranchChanges | None:
    repo_dir, seams = context.target_worktree, BaselineSeams()
    target_sha = _target_head(context, seams)
    changed = _pr_paths(repo_dir, seams, target_sha, head) if target_sha else None
    tracked = _tracked_paths(repo_dir, [target_sha, head]) if target_sha and changed is not None else None
    return _BranchChanges(frozenset(changed), tracked) if changed is not None and tracked else None


def _source_at(context: FlowContext, head: str, path: str) -> str | None:
    try:
        shown = run_git(["show", f"{head}:{path}"], cwd=context.target_worktree, check=False)
    except (OSError, TimeoutError, UnicodeDecodeError):
        return None
    return shown.stdout if shown.returncode == 0 else None


@dataclass(frozen=True)
class _GateReaders:
    gh: Callable[[list[str]], str | None]
    branch_changes: Callable[[FlowContext, str], _BranchChanges | None] = _branch_changes
    source_at: Callable[[FlowContext, str, str], str | None] = _source_at


def _gh_reader(repo_dir: str, proxy_env: Mapping[str, str]) -> Callable[[list[str]], str | None]:
    return lambda args: _run_gh.stdout(["gh", *args], repo_dir, proxy_env)


def _read_twice[T](subject: str, read: Callable[[], T | None]) -> T:
    for _ in range(_READ_TRIES):
        found = read()
        if found is not None:
            return found
    raise _UnreadableError(subject)


def _gate_steps(log: str) -> list[list[str]]:
    # why: only the output of a gate step counts, because a test of an earlier step can print the same words
    outputs = []
    for step in _steps(log):
        header_end = next((index for index, line in enumerate(step) if line.startswith(_STEP_HEADER_END)), 0)
        if any(command in line for line in step[: header_end + 1] for command in _GATE_COMMANDS):
            outputs.append(step[header_end + 1 :])
    return outputs


def _time_and_limit(message: str) -> tuple[float, float] | None:
    if relative := _RELATIVE_BREACH.search(message):
        seconds, median, tolerance, min_delta = map(float, relative.groups())
        return seconds, max(median * (1 + tolerance / 100), median + min_delta)
    breach = _CEILING_BREACH.search(message) or _BUDGET_BREACH.search(message)
    return (float(breach[1]), float(breach[2])) if breach else None


def _parse_gate_output(log: str) -> _GateOutput | None:
    lines = [line for step in _gate_steps(log) for line in step]
    errors = [error[1] for line in lines if (error := _ERROR_LINE.match(line))]
    judged = next((found for message in errors if (found := _time_and_limit(message))), None)
    if judged is None:
        return None
    return _GateOutput(*judged, frozenset(_NAMED_TEST_CLASS.findall("\n".join(lines))))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _shown_name_pattern(job_id: str, properties: Mapping[str, str]) -> re.Pattern[str] | None:
    if "name" not in properties:
        return re.compile(rf"{re.escape(job_id)}(?: \(.*\))?")
    scalar = _PLAIN_OR_QUOTED.fullmatch(properties["name"].strip())
    if scalar is None:
        return None
    name = next(group for group in scalar.groups() if group)
    fixed_parts = _EXPRESSION.split(name)
    # why: GitHub appends the matrix values itself only to a name that holds no expression
    suffix = r"(?: \(.*\))?" if len(fixed_parts) == 1 and "strategy" in properties else ""
    return re.compile(".*".join(map(re.escape, fixed_parts)) + suffix)


def _job_block(job_id: str, lines: Sequence[str]) -> _JobBlock | None:
    depth = min((_indent(line) for line in lines), default=0)
    properties: dict[str, str] = {}
    for line, following in zip(lines, [*lines[1:], ""], strict=True):
        if _indent(line) == depth and (item := _JOB_PROPERTY.fullmatch(line)):
            properties[item[2]] = "" if item[2] == "name" and _indent(following) > depth else item[3] or ""
    pattern = _shown_name_pattern(job_id, properties)
    return _JobBlock("\n".join(lines), pattern) if pattern else None


def _jobs_section(workflow: str) -> list[str] | None:
    lines = [line.rstrip() for line in workflow.splitlines()]
    meaningful = [line for line in lines if line and not line.lstrip().startswith("#")]
    if meaningful.count("jobs:") != 1:
        return None
    after = meaningful[meaningful.index("jobs:") + 1 :]
    return after[: next((index for index, line in enumerate(after) if _indent(line) == 0), len(after))]


def _job_bodies(section: Sequence[str]) -> list[tuple[str, list[str]]] | None:
    depth = _indent(section[0]) if section else 0
    bodies: list[tuple[str, list[str]]] = []
    for line in section:
        if _indent(line) > depth and bodies:
            bodies[-1][1].append(line)
        elif (key := _JOB_KEY.fullmatch(line)) and _indent(line) == depth:
            bodies.append((key[2], []))
        else:
            return None
    return bodies


def _job_blocks(workflow: str) -> list[_JobBlock] | None:
    section = _jobs_section(workflow)
    bodies = _job_bodies(section) if section is not None else None
    if bodies is None:
        return None
    blocks = [_job_block(job_id, block_lines) for job_id, block_lines in bodies]
    # why: a job name that cannot be read could be the shown one, so no other block is taken for it
    return None if None in blocks else [block for block in blocks if block]


def _block_of_job(workflow: str, job_name: str) -> str | None:
    matching = [block for block in _job_blocks(workflow) or [] if block.shown_name.fullmatch(job_name)]
    return matching[0].text if len(matching) == 1 else None


def _in_tests_folder(path: str) -> bool:
    return "tests" in path.split("/")[:-1]


def _named_test_files(job_block: str, tracked: Iterable[str]) -> list[str]:
    named = {token.removeprefix("./") for token in _PYTHON_PATH.findall(job_block)}
    return sorted(path for path in named & set(tracked) if _in_tests_folder(path) or "/test_" in f"/{path}")


def _conftests(paths: Iterable[str]) -> set[str]:
    return {path for path in paths if PurePosixPath(path).name == "conftest.py"}


def _beside_or_above(files: Iterable[str], name: str) -> set[str]:
    return {str(folder / name) for file in files for folder in PurePosixPath(file).parents}


def _holds_test_class(path: str, test_class: str) -> bool:
    if not path.endswith(".py"):
        return False
    parts = path.removesuffix(".py").split("/")
    roots = [0, *(index for index, part in enumerate(parts) if part == "tests")]
    return any(f"{test_class}.".startswith(f"{'.'.join(parts[root:])}.") for root in roots)


def _json_or_none(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


@dataclass(frozen=True)
class _TouchCheck:
    context: FlowContext
    head: str
    readers: _GateReaders
    branch: _BranchChanges

    def _run_origin(self, run_id: str) -> tuple[str, int] | None:
        if not run_id.isdecimal():
            return None
        run = _json_or_none(self.readers.gh(["api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}"]))
        if not isinstance(run, dict):
            return None
        path, attempt = str(run.get("path") or "").split("@")[0], run.get("run_attempt")
        known = _WORKFLOW_PATH.fullmatch(path) is not None and path in self.branch.tracked
        return (path, attempt) if known and type(attempt) is int and attempt > 0 else None

    def _red_jobs(self, run: FailedRun, attempt: int) -> list[Mapping[str, Any]] | None:
        args = ["run", "view", str(run.run_id), "--attempt", str(attempt), "--json", "jobs"]
        viewed = _json_or_none(self.readers.gh(args))
        jobs = viewed.get("jobs") if isinstance(viewed, dict) else None
        if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
            return None
        red = _red_shard_jobs(run.name, jobs) or [job for job in jobs if job.get("name") == run.name]
        return red or None

    def _output_of(self, run_id: str, attempt: int, job: Mapping[str, Any]) -> _GateOutput | None:
        job_id = str(job.get("databaseId") or "")
        if not job_id.isdecimal():
            return None
        log = self.readers.gh(["run", "view", run_id, "--attempt", str(attempt), "--log", "--job", job_id])
        return _parse_gate_output(log) if log else None

    def _earlier_output(self, run: FailedRun, attempt: int, job_name: str) -> _GateOutput:
        def read() -> _GateOutput | None:
            named = [job for job in self._red_jobs(run, attempt) or [] if job.get("name") == job_name]
            return self._output_of(str(run.run_id), attempt, named[0]) if len(named) == 1 else None

        return _read_twice(_GATE_OUTPUT, read)

    def _imported_test_modules(self, path: str, index: ModuleIndex) -> set[str] | None:
        source = self.readers.source_at(self.context, self.head, path)
        tree = parse_source(source) if source is not None else None
        if tree is None:
            return None
        bindings = import_bindings(tree, path, index)
        modules = {*bindings.module_aliases.values(), *(item.module_path for item in bindings.symbol_imports)}
        return set(filter(_in_tests_folder, modules))

    def _loaded_test_modules(self, roots: Iterable[str]) -> set[str] | None:
        index = build_module_index(self.branch.tracked)
        waiting, loaded, all_read = set(roots), set[str](), True
        while waiting:
            path = waiting.pop()
            loaded.add(path)
            imported = self._imported_test_modules(path, index)
            all_read = all_read and imported is not None
            packages = set(filter(_in_tests_folder, _beside_or_above([path], "__init__.py") & self.branch.tracked))
            waiting |= (packages | (imported or set())) - loaded
        # why: a changed file touches the job whatever an unread file imports, so the order of the walk does not count
        return loaded if all_read or loaded & self.branch.changed else None

    def _job_files(self, workflow_path: str, job_name: str) -> set[str] | None:
        workflow, tracked = self.readers.source_at(self.context, self.head, workflow_path), self.branch.tracked
        block = _block_of_job(workflow, job_name) if workflow else None
        if block is None:
            return None
        if named := _named_test_files(block, tracked):
            loaded = self._loaded_test_modules({*named, *(_beside_or_above(named, "conftest.py") & tracked)})
            return None if loaded is None else {workflow_path, *loaded}
        # why: a shard runs a generated list of test files, so the workflow does not say which conftest.py applies
        return {workflow_path, *(_conftests(tracked) if _RUNS_PYTEST.search(block) else ())}

    def _changes_one_of(self, job_files: Iterable[str], outputs: Iterable[_GateOutput]) -> bool:
        changed = self.branch.changed
        if changed & set(job_files) or any(_GATE_OWN_PATH.fullmatch(path) for path in changed):
            return True
        named = {test_class for output in outputs for test_class in output.test_classes}
        known = self.branch.tracked | changed
        holding = {path for path in known if any(_holds_test_class(path, test_class) for test_class in named)}
        return bool(changed & (holding | _beside_or_above(holding, "conftest.py")))

    def _timed_job(self, run: FailedRun, origin: tuple[str, int], job: Mapping[str, Any]) -> _TimedJob:
        (workflow_path, attempt), run_id, job_name = origin, str(run.run_id), str(job.get("name") or "")
        if not failure_detail(run.name, job)["timing_gate"]:
            return _TimedJob(run.name, job_name, run_id, untouched=False)
        job_files = _read_twice(_JOB_WORKFLOW, lambda: self._job_files(workflow_path, job_name))
        newest = _read_twice(_GATE_OUTPUT, lambda: self._output_of(run_id, attempt, job))
        if self._changes_one_of(job_files, [newest]):
            return _TimedJob(run.name, job_name, run_id, untouched=False)
        if attempt == 1:
            return _TimedJob(run.name, job_name, run_id, untouched=True, newest=newest)
        earlier = self._earlier_output(run, attempt - 1, job_name)
        return _TimedJob(run.name, job_name, run_id, not self._changes_one_of(job_files, [earlier]), newest, earlier)

    def timed_jobs(self, run: FailedRun) -> list[_TimedJob]:
        origin = _read_twice(_JOB_WORKFLOW, lambda: self._run_origin(str(run.run_id)))
        red_jobs = _read_twice(_TEST_RESULT, lambda: self._red_jobs(run, origin[1]))
        return [self._timed_job(run, origin, job) for job in red_jobs]


def _timed_jobs(context: FlowContext, head: str, runs: Sequence[FailedRun], readers: _GateReaders) -> list[_TimedJob]:
    branch = _read_twice(_BRANCH_CHANGES, lambda: readers.branch_changes(context, head))
    check = _TouchCheck(context, head, readers, branch)
    return [job for run in runs for job in check.timed_jobs(run)]
