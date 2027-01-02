from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from sandbox_executor.last_test_run import KIND_RESOLVER_PRE_PUSH, SuiteRun, ran_tests, record_suite_run
from sandbox_executor.redaction import redact_agent_secrets

# why: the host's input payload never carries this key, so its absence means the resolver wrote no result.
RESOLVER_RESULT_MARKER = "resolver"
# why: the container opens its error with this text when it refuses the workspace, so no resolver has started.
PREPARATION_FAILED = "Review preparation failed"
# why: half the 2,000-character error context bound, so a short error plus its tail survives the halt reason intact.
OUTPUT_TAIL_MAX_CHARS = 1000
# why: only these keys of the resolver's test record cross to the host, which validates each value before use.
TEST_RUNS_KEY = "test_runs"
RESOLVER_TEST_RUN_KEYS = ("test_mode", "test_seconds", "test_run_error", TEST_RUNS_KEY)
# why: a passed verification reports what it ran on an entry with no source, because the entry stands for no run.
RAN_FULL_SUITE_KEY = "ran_full_suite"
RAN_TEST_FILES_KEY = "ran_test_files"
# why: a test run entry crosses from the container to the host, so its source is checked against this closed list.
TEST_RUN_ENTRY_SOURCES = frozenset(
    {
        "impacted_precheck",
        "selection_rerun",
        "rerun_same_env",
        "rerun_scrubbed_env",
        "rerun_base_snapshot",
        "flaky_rerun",
        "serial_rerun",
        "parent_sync_targeted",
        "parent_sync_full",
        "self_check_base_test",
        "criterion_proof_head",
        "criterion_proof_base",
    }
)


def bounded_output_tail(text: str | None, limit: int = OUTPUT_TAIL_MAX_CHARS) -> str:
    redacted = redact_agent_secrets(text or "").strip()
    return redacted if len(redacted) <= limit else "…" + redacted[-limit:]


def has_resolver_result(data: Mapping[str, Any]) -> bool:
    return data.get(RESOLVER_RESULT_MARKER) is True


def _whole_number(raw: Any) -> int | None:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def resolver_error_text(error: Any, exit_code: Any = None, output_tail: Any = None) -> str | None:
    code = _whole_number(exit_code)
    if not error and not code:
        return None
    message = redact_agent_secrets(str(error)) if error else f"Resolver container exited with code {code}"
    if code and f"code {code}" not in message:
        message += f" (resolver exit code {code})"
    tail = bounded_output_tail(str(output_tail)) if output_tail else ""
    if tail and tail.removeprefix("…") not in message:
        message += f"; output tail: {tail}"
    return message


@dataclass(frozen=True)
class ContainerResolverResult:
    raw_dispositions: Any
    head_sha: str
    lint_passed: bool
    tests_passed: bool
    error: str | None
    rejected_patch: str | None = None
    rejected_patch_text: str = ""
    failed_tests: tuple[str, ...] = ()
    test_summary: str | None = None
    test_run: Mapping[str, Any] = field(default_factory=dict)


def rejected_attempt_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    patch = data.get("rejected_patch")
    tests = data.get("failed_tests")
    summary = data.get("test_summary")
    patch_text = data.get("rejected_patch_text")
    return {
        "rejected_patch": redact_agent_secrets(patch) if isinstance(patch, str) and patch else None,
        "rejected_patch_text": redact_agent_secrets(patch_text) if isinstance(patch_text, str) else "",
        "failed_tests": tuple(redact_agent_secrets(t) for t in tests if isinstance(t, str))
        if isinstance(tests, list)
        else (),
        "test_summary": redact_agent_secrets(summary) if isinstance(summary, str) and summary else None,
    }


def _reported_ran_tests(entry: Mapping[str, Any]) -> dict[str, Any]:
    if RAN_FULL_SUITE_KEY in entry:
        return {"full_suite": True} if entry[RAN_FULL_SUITE_KEY] is True else {}
    files = entry[RAN_TEST_FILES_KEY]
    listed = isinstance(files, list) and all(isinstance(name, str) and name.strip() for name in files)
    return {"selected_tests": tuple(files)} if listed and files else {}


def _tests_ran_by_a_passed_verification(test_runs: Any) -> dict[str, Any]:
    reported = [
        entry
        for entry in (test_runs if isinstance(test_runs, list) else ())
        if isinstance(entry, Mapping)
        and "source" not in entry
        and (RAN_FULL_SUITE_KEY in entry or RAN_TEST_FILES_KEY in entry)
    ]
    return _reported_ran_tests(reported[-1]) if reported else {}


def _record_resolver_tests(result: ContainerResolverResult, base_sha: str, iteration: int | None) -> None:
    reported = result.test_run
    # why: the container always reports the mode and reports the seconds only for a run that started.
    started = "test_mode" not in reported or reported.get("test_seconds") is not None
    failed = bool(result.failed_tests) or (started and result.lint_passed and not result.tests_passed)
    measured_pass = started and result.tests_passed and not failed and not reported.get("test_run_error")
    # why: the full mode also covers a run of the impacted tests alone, so only the reported entry says what a pass ran.
    ran = _tests_ran_by_a_passed_verification(reported.get(TEST_RUNS_KEY)) if measured_pass else {}
    # why: a targeted pass as the only run of a stage would hide the Stage 3 names a halt falls back to.
    stage_has_an_earlier_run = bool(ran) and ran_tests()
    if failed or (measured_pass and (reported.get("test_mode") == "full" or stage_has_an_earlier_run)):
        pre_push = SuiteRun(KIND_RESOLVER_PRE_PUSH, result.head_sha, base_sha, not failed, result.failed_tests)
        record_suite_run(replace(pre_push, iteration=iteration, **ran))


# why: a non-zero exit or a missing resolver marker is always a failed pass, never a pass with no changes.
def read_container_resolver_result(
    data: Mapping[str, Any],
    exit_code: int,
    fallback_head_sha: str,
) -> ContainerResolverResult:
    if not has_resolver_result(data) and (exit_code != 0 or "dispositions" not in data):
        recorded_error = data.get("error")
        if isinstance(recorded_error, str) and recorded_error.strip():
            error = resolver_error_text(recorded_error, exit_code, data.get("output_tail"))
        else:
            how = "exited cleanly" if exit_code == 0 else f"exited with code {exit_code}"
            error = f"Resolver container {how} and produced no resolver result"
        return ContainerResolverResult(
            raw_dispositions=[],
            head_sha=fallback_head_sha,
            lint_passed=False,
            tests_passed=False,
            error=error,
        )
    result = ContainerResolverResult(
        raw_dispositions=data.get("dispositions"),
        head_sha=str(data.get("head_sha") or fallback_head_sha or "").strip(),
        lint_passed=bool(data.get("lint_passed", True)),
        tests_passed=bool(data.get("tests_passed", True)),
        error=resolver_error_text(data.get("error"), exit_code, data.get("output_tail")),
        **rejected_attempt_fields(data),
        test_run={key: data[key] for key in RESOLVER_TEST_RUN_KEYS if key in data},
    )
    _record_resolver_tests(result, fallback_head_sha, _whole_number(data.get("iteration")))
    return result
