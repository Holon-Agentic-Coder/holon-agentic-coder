from __future__ import annotations

import json
import os
import shlex
from collections.abc import Sequence
from typing import Any

from sandbox_executor.entrypoint.contradicting_test_proof import weakenings
from sandbox_executor.entrypoint.executor.impacted_tests import resolve_impacted_tests
from sandbox_executor.entrypoint.targeted_test_mode import UNIT_TEST_MARKER_SELECTION as UNIT_TEST_MARKER_SELECTION
from sandbox_executor.entrypoint.targeted_test_mode import select_targeted_tests, targeted_impacted_command
from sandbox_executor.entrypoint.test_failure_classify import _merge_base
from sandbox_executor.entrypoint.widened_test_guard import described
from sandbox_executor.env_resolve import env_value
from sandbox_executor.execution_notes_format import own_execution_notes_for_branch
from sandbox_executor.module_budget_guard import MODULE_BUDGET_CONFIG
from sandbox_executor.out_of_touch_set_evidence import (
    CONTRADICTING_TEST_REASON,
    UncheckableTestError,
    parsed_test,
    repaired_source,
    source_on_main,
    widened_test_files,
)
from sandbox_executor.plan_artifact_format import own_plan_artifacts_for_branch
from sandbox_executor.review_intent_section import intent_section_at_head, place_intent_section
from sandbox_executor.review_report import (
    VALID_REJECTION_REASONS,
    FindingDisposition,
    FindingRow,
    deserialize_finding_dispositions,
    serialize_finding_disposition,
)
from sandbox_executor.touch_set import TouchSet

__all__ = [
    "FindingDisposition",
    "FindingRow",
    "deserialize_finding_dispositions",
    "serialize_finding_disposition",
]
_VIOLATION = "weakened_test_violation"


def _read_json_payload(path: str | None) -> Any:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _parse_positive_int(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return None


def _parse_reviewers(raw: Any) -> tuple[int, ...]:
    if not isinstance(raw, list):
        return (1,)
    revs = tuple(int(r) for r in raw if isinstance(r, int))
    return revs or (1,)


def _parse_finding_row(item: dict[str, Any], index: int) -> tuple[FindingRow, str]:
    ident = str(item.get("id") or f"R1-F{index}").strip()
    row = FindingRow(
        id=ident,
        severity=str(item.get("severity") or "nit").strip().lower(),
        path=str(item.get("path") or item.get("file") or "").strip(),
        line=_parse_positive_int(item.get("line")),
        reviewers=_parse_reviewers(item.get("reviewers")),
        summary=str(item.get("summary") or "").strip(),
        recommendation=str(item.get("recommendation") or "not supplied").strip(),
    )
    intro_id = str(item.get("introduced_by_action_id") or "").strip()
    return row, intro_id


def _load_resolver_findings(findings_file: str | None) -> tuple[list[FindingRow], dict[str, str]]:
    payload = _read_json_payload(findings_file)
    raw_items = payload.get("findings", []) if isinstance(payload, dict) else payload
    if not isinstance(raw_items, list):
        return [], {}
    rows: list[FindingRow] = []
    action_ids: dict[str, str] = {}
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            continue
        row, intro_id = _parse_finding_row(item, idx)
        rows.append(row)
        if intro_id:
            action_ids[row.id] = intro_id
    return rows, action_ids


def _parse_touch_set(raw: Any) -> TouchSet | None:
    if isinstance(raw, TouchSet):
        entries = tuple(entry for entry in raw.entries if entry.path)
        return TouchSet(entries) if entries else None
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence) or not raw:
        return None
    parsed = TouchSet.from_row(list(raw))
    if parsed is None:
        return None
    entries = tuple(entry for entry in parsed.entries if entry.path)
    return TouchSet(entries) if entries else None


def _load_resolver_touch_set(findings_file: str | None) -> tuple[str, ...]:
    payload = _read_json_payload(findings_file)
    if not isinstance(payload, dict):
        return ()
    parsed = _parse_touch_set(payload.get("touch_set"))
    return tuple(entry.path for entry in parsed.entries) if parsed else ()


def _own_flow_markdown_paths(head_branch: str) -> tuple[str, ...]:
    if not head_branch:
        return ()
    paths = list(own_plan_artifacts_for_branch(head_branch))
    own_notes = own_execution_notes_for_branch(head_branch)
    if own_notes:
        paths.append(own_notes)
    return tuple(dict.fromkeys(paths))


def _touch_set_prompt_section(touch_set: Any, head_branch: str = "") -> str:
    parsed = _parse_touch_set(touch_set)
    if parsed is None:
        return ""
    allowed = "\n".join(f"- `{entry.path}`" for entry in parsed.entries)
    own_markdown = _own_flow_markdown_paths(head_branch)
    flow_markdown_note = ""
    if own_markdown:
        listed = ", ".join(f"`{path}`" for path in own_markdown)
        flow_markdown_note = (
            f"For `lint-md` or markdown hygiene findings, you may also edit or format this flow's own markdown "
            f"artifacts ({listed}); other intents' `plans/` or `executions/` files and unrelated files remain "
            "forbidden.\n"
        )
    return (
        "\n## Allowed Touch Set\n"
        "You may ONLY edit files matching the plan Touch Set below; never edit, add, or delete any file outside "
        "this list (the pre-commit guard refuses out-of-set edits):\n"
        f"{allowed}\n"
        f"{flow_markdown_note}"
        "If fixing a finding requires editing a file outside this Touch Set, do NOT edit the unlisted file; "
        'instead record a structured disposition (`"disposition": "open"`, or `"rejected"` with '
        '`"rejection_reason": "out of scope"` for a `nit` only when the finding\'s named file is outside the intent '
        'scope / Touch Set) whose `"evidence"` explicitly names the required external '
        "paths, listing every required repository-relative path, comma-separated, after the marker on one line "
        "(for example `requires out-of-touch-set edit: path/to/file.py, path/to/other_test.py`).\n"
    )


def _widened_test_prompt_section(repo_dir: str, head_branch: str) -> str:
    guarded = widened_test_files(repo_dir, head_branch)
    if not guarded:
        return ""
    listed = "\n".join(f"- `{path}`" for path in guarded)
    return (
        "\n## Tests From Main You May Repair\n"
        f"The engine added these files to the Touch Set for one reason: {CONTRADICTING_TEST_REASON}.\n"
        f"{listed}\n"
        "Repair only their set-up, so the same checks hold for this change: fixtures, input data, imports, the "
        "helper arguments that the helper does not compare and the arguments of a call that is passed to a helper. "
        "The pre-commit guard compares each file with main and refuses the whole commit when a repair removes or "
        "changes an `assert`, `raises`, `warns` or `assert...` call, or a `raise AssertionError` that a test or a "
        "helper it calls runs itself, or the condition or loop around one of them; removes, renames or redefines a "
        "test function or class; removes a call of a helper that checks, or redefines that helper; changes a "
        "`parametrize` list, a decorator of a test or a function in the file that supplies the cases; changes a "
        "constant of the module or test class that a check reads, except in the free forms below; changes a literal "
        "expected value (also by an item assignment or a method such as `update` or `sort`, as an argument that a "
        "helper of this file compares, as the default of one, as the return value of a function of this file that "
        "the test only compares, in a row of a local list or table that a checked loop goes over, or on an "
        "attribute that the test only compares, such as `self.expected`, set in the test or in `setup_method`), how "
        "many rows a checked loop goes over, or the size or plain value of a fixture that such a loop, a skip or a "
        "branch around a check reads; writes a plain value over a name that a check compares, puts one into it or "
        "sets it from itself, as in `waits = [5]`, `found = SimpleNamespace(title='a')` or `waits = waits[:1]` "
        "before the check, also in `setup_method` or a class of this file such as a fake with `self.calls`; gives a "
        "parameter of a test a default; removes or replaces a call inside a `raises` or `warns` block, or adds a "
        "`raise` or an `assert` to it; adds `skip`, `skipif`, `xfail`, `importorskip` or an early `return`, or "
        "changes the condition of one; or deletes or renames the file.\n"
        "A constant that an `assert` reads is free only as an argument of the call under test, in two forms. (1) A "
        "comparison whose other side is a plain value: a literal, a directly parametrized name, or a name that this "
        "file sets only to such values (a list, dict or set that is only compared or looped over), as in "
        "`title_of(GIVEN) == 'a'`. (2) A call asserted without a comparison, on an imported function or module or "
        "on an object that the test or a fixture of this file creates from an imported class, as in `assert "
        "store.has(GIVEN)`, when its only argument is input data of this file or each of its arguments is a plain "
        "value. It stays refused next to any other value (`found == Path(WANTED)`, `self.found == Path(WANTED)`, an "
        "imported value); in an asserted call that also takes a result, a fixture or an object (`matches(found, "
        "WANTED)`, `title_of(tmp_path, GIVEN)`); in the receiver of an asserted call (`Path(WANTED).is_file()`); "
        "and in a call on a `conftest.py` fixture, a helper or class of this file or an object from a factory, when "
        "it is asserted without a comparison or its method is named like one of `str`, `list`, `dict` or `set` "
        "(`client.get(GIVEN)`). Repair such input through a fixture or a local value instead.\n"
        "Input that a check also compares, such as a `row` that the test saves and then compares, may change only "
        "before the test first passes it to other code; the arguments of a builtin or a call that builds a value "
        "next to a result (`found == json.dumps(wanted)`) are expected values.\n"
        "A module or class constant that a checked loop goes over is compared whole, so its input rows are not free "
        "either. Leave it alone and build the input again inside the loop, before the check, as in `given = "
        "{'title': given['name']}`.\n"
        "The guard does not see every weakening. Also not allowed, for example: a removed call under test; a result "
        "set with `setattr`; a stub, patch or local function in place of the code a check calls; a changed argument "
        "of an unknown function on the expected side, as in `title_of(row) == normalise(wanted)`; a changed expected "
        "value that a fixture supplies, as in `assert title_of(row) == wanted` with a fixture `wanted`; fewer rows in "
        "a list inside another value, as in a loop over `data['rows']` or `data.rows`; and a changed expected value "
        "that the test reads by key, index or attribute from a row or object when another part of it goes to the call "
        "under test, or that it passes to a constructor, as in `Case(expected='a')`.\n"
        "If a check itself is wrong for this change, leave the file alone and record the finding as `open` with "
        "that check in its `evidence`.\n"
    )


def _refusal_of_file(repo_dir: str, merge_base: str, path: str) -> str | None:
    try:
        on_main = source_on_main(repo_dir, merge_base, path)
        if on_main is None:
            return None
        found = weakenings(parsed_test(on_main), parsed_test(repaired_source(repo_dir, path)))
    except UncheckableTestError as exc:
        return f"{path}: {exc}"
    return f"{path}: {described(found)}" if found else None


def weakened_test_refusal(repo_dir: str, head_branch: str, commit: str) -> str | None:
    guarded = widened_test_files(repo_dir, head_branch, commit)
    if not guarded:
        return None
    merge_base = _merge_base(repo_dir, env_value("HOLON_TARGET_BRANCH") or "main")
    if merge_base is None:
        return f"{_VIOLATION}: no merge base with main to compare {', '.join(guarded)} with"
    refusals = [refusal for path in guarded if (refusal := _refusal_of_file(repo_dir, merge_base, path))]
    if not refusals:
        return None
    return f"{_VIOLATION}: resolver weakened {len(refusals)} test file(s) compared with main: {' | '.join(refusals)}"


def _impacted_test_prompt_line(repo_dir: str, candidate_paths: Sequence[str]) -> str:
    if not repo_dir or not os.path.isdir(repo_dir):
        return ""
    selection = resolve_impacted_tests(repo_dir, candidate_paths)
    if selection.runs_full_suite:
        return ""
    return (
        "- For fast iteration, run the AST-impacted tests for this change first with "
        f"`{shlex.join(targeted_impacted_command(selection.files))}`.\n"
    )


def _resolver_impacted_paths(findings: list[FindingRow], touch_set: Any) -> tuple[str, ...]:
    parsed = _parse_touch_set(touch_set)
    touch_paths = [entry.path for entry in parsed.entries] if parsed else []
    return tuple(dict.fromkeys([*touch_paths, *(row.path for row in findings)]))


_FULL_VERIFICATION = "`uv run task lint` and `uv run task test`"
_TARGETED_VERIFICATION = "`uv run task lint` and the targeted tests named below"
# why: the sentence names no test command, so the targeted prompt has no full-suite instruction even in the rule.
_CI_RUNS_EVERY_TEST = (
    "never run the complete test suite here, because merge-request CI runs every test before the merge.\n"
)


def _targeted_test_prompt_line(repo_dir: str, findings: list[FindingRow], touch_set: Any) -> str:
    files = select_targeted_tests(
        repo_dir, _resolver_impacted_paths(findings, touch_set), [row.path for row in findings]
    )
    if not files:
        return f"- No targeted tests were found for these findings, so run no tests; {_CI_RUNS_EVERY_TEST}"
    return (
        "- Run only the targeted tests (the tests the findings name plus the tests that import the changed modules) "
        f"with `{shlex.join(targeted_impacted_command(files))}`; {_CI_RUNS_EVERY_TEST}"
    )


def _build_resolver_prompt(
    repo_dir: str,
    head_branch: str,
    iteration: int,
    findings: list[FindingRow],
    dispositions_path: str,
    **kwargs: Any,
) -> str:
    serialized = [
        {
            "id": row.id,
            "severity": row.severity,
            "path": row.path,
            "line": row.line,
            "summary": row.summary,
            "recommendation": row.recommendation,
        }
        for row in findings
    ]
    reasons = ", ".join(f"`{r}`" for r in VALID_REJECTION_REASONS if r != "no-convergence")
    has_ci = any(row.id.startswith("FIND-CI") for row in findings)
    targeted = kwargs.get("targeted_tests") is True
    verification = _TARGETED_VERIFICATION if targeted else _FULL_VERIFICATION
    ci_instruction = (
        "- For `FIND-CI` findings, inspect the failing linters or tests, fix the underlying errors, and verify "
        f"locally with {verification} before marking `applied`.\n"
        if has_ci
        else ""
    )
    touch_set = kwargs.get("touch_set")
    touch_section = _touch_set_prompt_section(touch_set, head_branch=head_branch)
    impacted_line = (
        _targeted_test_prompt_line(repo_dir, findings, touch_set)
        if targeted
        else _impacted_test_prompt_line(repo_dir, _resolver_impacted_paths(findings, touch_set))
    )
    prompt = (
        f"# Holon Stage 4 Resolver Pass (Iteration {iteration})\n\n"
        f"You are operating in `{repo_dir}` on branch `{head_branch}`.\n"
        "Adjudicate EVERY finding below (critical, important, and nit) to exactly one disposition:\n"
        f"- `applied`: fix the code in the working tree so {verification} pass.\n"
        f"- `rejected`: provide a one-line `rejection_reason` from: {reasons}. To reject a `critical` or "
        "`important` finding you must also give an `evidence` value naming the code you checked "
        "(`path/to/file.py:LINE` or a test such as `tests/test_x.py::test_name`); `out of scope` alone is not "
        "accepted for them, and a rejection without both stays open.\n"
        "- `open`: a finding you could neither fix nor reject with evidence; it goes to the next iteration.\n"
        "- For `nit` findings: reject with `rejection_reason` `out of scope` ONLY when the finding's named file is "
        "outside the intent scope; a `nit` on an in-scope file must be `applied` or rejected with a substantive "
        "reason (`not diff-grounded`, `inaccurate`, or `conflicting with a higher-severity finding`).\n"
        "- A `nit` asking to remove a docstring or non-`# why:` comment is always `applied` (never rejected).\n"
        f"{ci_instruction}"
        f"{impacted_line}"
        "A `uv.lock` change that no `pyproject.toml` dependency or `requires-python` change explains is a defect: "
        "revert it with `git checkout <base> -- uv.lock`, run `uv` only with `UV_FROZEN=1`, and never "
        "commit an incidental rewrite.\n"
        "A module over its line limit is fixed by splitting it into smaller modules; never edit the frozen module "
        f"budget configuration (`{MODULE_BUDGET_CONFIG}`): the harness reverts any unauthorised change to it.\n"
        "The workspace is the shared flow worktree, so never move HEAD in it: no `git checkout <commit-or-branch>`, "
        "`git switch`, `git reset --hard`, `git stash` or `gh pr checkout` (restoring one file with "
        "`git checkout <rev> -- <path>` is fine); read other revisions with `git show <rev>:<path>`, `git diff` or "
        "`git log`.\n"
        "Never force-push or rewrite git history. Do not run git commit or git push yourself; leave your edits "
        "in the working tree so the harness can verify, attach review trailers, commit, and push. "
        f"Write the JSON list of dispositions to `{dispositions_path}` "
        "with keys `id`, `disposition`, `rejection_reason` and `evidence`.\n"
        f"{touch_section}{_widened_test_prompt_section(repo_dir, head_branch)}\n"
        f"```json\n{json.dumps(serialized, indent=2)}\n```\n"
    )
    section = intent_section_at_head(repo_dir, head_branch)
    return f"{place_intent_section(prompt, section)}\n" if section else prompt
