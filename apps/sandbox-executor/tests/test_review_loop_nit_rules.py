from __future__ import annotations

import json
from pathlib import Path

import pytest
from sandbox_executor.entrypoint.review_loop_prompt import _build_resolver_prompt
from sandbox_executor.review_ensemble import ReviewRequest, build_reviewer_prompt
from sandbox_executor.review_report import FindingRow

TEMPLATE_PATH = Path(__file__).resolve().parents[3] / "holon-config" / "prompts" / "review_loop.template.md"


def _nit_finding(path: str, summary: str, recommendation: str) -> FindingRow:
    return FindingRow(
        id="R1-F1",
        severity="nit",
        path=path,
        line=14,
        reviewers=(1,),
        summary=summary,
        recommendation=recommendation,
    )


def test_resolver_prompt_restricts_out_of_scope_nit_rejection_to_out_of_scope_files() -> None:
    in_scope_path = "apps/sandbox-executor/src/sandbox_executor/entrypoint/review_loop_prompt.py"
    finding = _nit_finding(in_scope_path, "Tighten variable name.", "Rename `x` to `finding_rows`.")

    prompt = _build_resolver_prompt(
        "/repo",
        "I-1-nit-rules",
        1,
        [finding],
        "/repo/tmp/dispositions.json",
        touch_set=(in_scope_path,),
    )

    assert (
        "reject with `rejection_reason` `out of scope` ONLY when the finding's named file is outside the intent scope"
        in prompt
    )
    assert "a `nit` on an in-scope file must be `applied` or rejected with a substantive reason" in prompt
    assert "`not diff-grounded`" in prompt
    assert "`inaccurate`" in prompt
    assert "`conflicting with a higher-severity finding`" in prompt
    assert "for a `nit` only when the finding's named file is outside the intent scope / Touch Set" in prompt


@pytest.mark.parametrize(
    "touch_set",
    [None, ("apps/sandbox-executor/src/sandbox_executor/entrypoint/review_loop_prompt.py",)],
)
def test_resolver_prompt_mandates_applying_docstring_and_comment_removal_nits(
    touch_set: tuple[str, ...] | None,
) -> None:
    finding = _nit_finding(
        "apps/sandbox-executor/src/sandbox_executor/entrypoint/review_loop_prompt.py",
        "Remove explanatory docstring on helper.",
        "Delete the docstring and non-why comment.",
    )

    prompt = _build_resolver_prompt(
        "/repo",
        "I-1-nit-rules",
        2,
        [finding],
        "/repo/tmp/dispositions.json",
        touch_set=touch_set,
    )

    assert (
        "A `nit` asking to remove a docstring or non-`# why:` comment is always `applied` (never rejected)." in prompt
    )


def test_resolver_prompt_preserves_critical_important_evidence_rule_and_serialized_findings() -> None:
    findings = [
        FindingRow("R1-F1", "critical", "src/a.py", 10, (1,), "Critical bug.", "Fix bug."),
        FindingRow("R1-F2", "important", "src/b.py", 22, (2,), "Important issue.", "Handle error."),
    ]

    prompt = _build_resolver_prompt(
        "/repo",
        "I-1-nit-rules",
        1,
        findings,
        "/repo/tmp/dispositions.json",
        touch_set=("src/a.py", "src/b.py"),
    )

    assert "`out of scope` alone is not accepted" in prompt
    assert "## Allowed Touch Set" in prompt
    assert "- `src/a.py`" in prompt
    assert "- `src/b.py`" in prompt
    json_block = prompt.split("```json\n", maxsplit=1)[1].split("\n```", maxsplit=1)[0]
    parsed = json.loads(json_block)
    assert [row["id"] for row in parsed] == ["R1-F1", "R1-F2"]
    assert [row["severity"] for row in parsed] == ["critical", "important"]


def test_review_loop_template_states_both_nit_rules_and_renders() -> None:
    template_text = TEMPLATE_PATH.read_text(encoding="utf-8")

    assert (
        "A Nit may be rejected as `out of scope` only when its named file is\n   outside the intent scope"
        in template_text
    )
    assert "a Nit on an in-scope file must be `applied` or rejected with a substantive reason" in template_text
    assert (
        "A Nit asking to remove a\n   docstring or non-`# why:` comment is always `applied` (never rejected)."
        in template_text
    )

    request = ReviewRequest(
        repo_dir="/repo",
        head_sha="abc123def456",
        base_ref="main",
        pr_title="Enforce resolver Nit adjudication rules",
        pr_body="Tighten Nit adjudication rules for Stage 4.",
        diff_text="diff --git a/a.py b/a.py\n+x = 1\n",
        iteration=1,
    )
    rendered = build_reviewer_prompt(template_text, request, "tmp/review/report.md")

    assert "/repo" in rendered
    assert "abc123def456" in rendered
    assert "main" in rendered
    assert "Enforce resolver Nit adjudication rules" in rendered
    assert "Tighten Nit adjudication rules for Stage 4." in rendered
    assert "diff --git a/a.py b/a.py" in rendered
    assert "A Nit may be rejected as `out of scope` only when its named file is" in rendered
    assert "docstring or non-`# why:` comment is always `applied` (never rejected)." in rendered
