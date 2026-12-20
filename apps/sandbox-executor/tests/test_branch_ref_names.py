from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sandbox_executor import calibration_diff
from sandbox_executor.calibration.branches import extract_branch_components
from sandbox_executor.calibration.generate import _calibrated_branch_name
from sandbox_executor.calibration.predicted import metric_from_intent_branch
from sandbox_executor.entrypoint.execution_workspace import resolve_partial_head
from sandbox_executor.entrypoint.executor.branch_refs import (
    execution_branch_ref,
    fallback_intent_branch,
    plan_branch_prefix,
)
from sandbox_executor.entrypoint.taken_ids import taken_child_ids
from sandbox_executor.ref_names import INTENT_SUFFIX, from_branch_ref, to_branch_ref

ROUND_TRIP_IDS = [
    "I-123-slug",
    "I-123-slug/P-456-ANA-G4N",
    "I-123-slug/P-456-ANA-G4N/E-789-ANA-G4N",
    "I-123-slug_",
    "I-123-slug_/P-456-ANA-G4N_",
    "I-123-slug_/P-456-ANA-G4N_/E-789-ANA-G4N_",
]


@pytest.mark.parametrize("bare_id", ROUND_TRIP_IDS)
def test_round_trip_between_bare_id_and_branch_ref(bare_id: str) -> None:
    ref = to_branch_ref(bare_id)
    assert ref == f"{bare_id}{INTENT_SUFFIX}"
    assert ref.endswith(INTENT_SUFFIX)
    assert from_branch_ref(ref) == bare_id
    assert not from_branch_ref(ref).endswith(INTENT_SUFFIX)


@pytest.mark.parametrize("bare_id", ROUND_TRIP_IDS)
def test_helpers_are_idempotent_and_trim_whitespace_and_slashes(bare_id: str) -> None:
    ref = to_branch_ref(bare_id)
    assert to_branch_ref(ref) == ref
    assert to_branch_ref(f"  {bare_id}/  ") == ref
    assert to_branch_ref(f"  {ref}/  ") == ref
    assert from_branch_ref(from_branch_ref(ref)) == bare_id
    assert from_branch_ref(f"  {ref}/  ") == bare_id
    assert from_branch_ref(f"  {bare_id}/  ") == bare_id


@pytest.mark.parametrize("bad_input", ["", "   ", "/", "///", "/_", "  /_  ", "/_/"])
def test_to_branch_ref_refuses_empty_input(bad_input: str) -> None:
    with pytest.raises(ValueError):
        to_branch_ref(bad_input)


@pytest.mark.parametrize(
    ("branch_ref", "expected_ids", "expected_branches"),
    [
        (
            "I-123-slug_/_",
            {"intent_id": "I-123-slug_", "plan_id": "", "execution_id": ""},
            {"intent_branch": "I-123-slug_/_", "plan_branch": "", "execution_branch": "I-123-slug_/_"},
        ),
        (
            "I-123-slug_/P-456-ANA-G4N_/_",
            {"intent_id": "I-123-slug_", "plan_id": "P-456-ANA-G4N_", "execution_id": ""},
            {
                "intent_branch": "I-123-slug_/_",
                "plan_branch": "I-123-slug_/P-456-ANA-G4N_/_",
                "execution_branch": "I-123-slug_/P-456-ANA-G4N_/_",
            },
        ),
        (
            "I-123-slug_/P-456-ANA-G4N_/E-789-ANA-G4N_/_",
            {"intent_id": "I-123-slug_", "plan_id": "P-456-ANA-G4N_", "execution_id": "E-789-ANA-G4N_"},
            {
                "intent_branch": "I-123-slug_/_",
                "plan_branch": "I-123-slug_/P-456-ANA-G4N_/_",
                "execution_branch": "I-123-slug_/P-456-ANA-G4N_/E-789-ANA-G4N_/_",
            },
        ),
    ],
)
def test_extract_branch_components_preserves_trailing_underscore_and_enforces_invariants(
    branch_ref: str,
    expected_ids: dict[str, str],
    expected_branches: dict[str, str],
) -> None:
    components = extract_branch_components(branch_ref)
    for key, expected in expected_ids.items():
        assert components[key] == expected
    for key, expected in expected_branches.items():
        assert components[key] == expected
    for key, value in components.items():
        if key.endswith("_id"):
            assert not value.endswith(INTENT_SUFFIX)
        if key.endswith("_branch") and value:
            assert value.endswith(INTENT_SUFFIX)


def test_metric_from_intent_branch_matches_standard_and_trailing_underscore_ids(tmp_path: Path) -> None:
    ledger = tmp_path / "holon-knowledge" / "ledger" / "intents.jsonl"
    ledger.parent.mkdir(parents=True)
    rows = [
        {
            "intent_id": "I-123-slug_",
            "metric": {"name": "latency_ms", "before": 100.0, "target_after": 50.0, "ev_per_unit": 1.0},
        },
        {
            "branch": "I-456-std/_",
            "metric": {"name": "errors", "before": 10.0, "target_after": 0.0, "ev_per_unit": 2.0},
        },
    ]
    ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    underscore_metric = metric_from_intent_branch("I-123-slug_/_", str(tmp_path))
    assert underscore_metric is not None
    assert underscore_metric.name == "latency_ms"

    standard_metric = metric_from_intent_branch("I-456-std/_", str(tmp_path))
    assert standard_metric is not None
    assert standard_metric.name == "errors"


def test_intent_target_branch_matches_bare_and_suffixed_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"branch": "I-123-slug_", "target_branch": "I-100-parent/P-101-ANA-G4N/_"},
        {"branch": "I-456-child/_", "target_branch": "I-200-parent/P-201-ANA-G4N/_"},
    ]
    monkeypatch.setattr(calibration_diff, "read_merged_rows_at_ref", lambda *_args, **_kwargs: rows)

    assert calibration_diff.intent_target_branch("I-123-slug_/_", "HEAD", ".") == "I-100-parent/P-101-ANA-G4N/_"
    assert calibration_diff.intent_target_branch("I-456-child/_", "HEAD", ".") == "I-200-parent/P-201-ANA-G4N/_"
    assert calibration_diff.intent_target_branch("   ", "HEAD", ".") == calibration_diff.DEFAULT_TARGET_BRANCH


def test_taken_child_ids_strips_leaf_suffix_without_stripping_trailing_underscore() -> None:
    seen_roots: list[str] = []

    class _FakeRepo:
        def run(self, args: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
            root = args[-1]
            seen_roots.append(root)
            stdout = f"{root}E-1-ANA-G4N/_\n" if root.startswith("refs/heads/") else f"{root}E-2-ANA-G4N/_\n"
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

    taken = taken_child_ids(_FakeRepo(), "I-123-slug_/P-456-ANA-G4N_/_", "E")
    assert taken == {"E-1-ANA-G4N", "E-2-ANA-G4N"}
    assert seen_roots == [
        "refs/heads/I-123-slug_/P-456-ANA-G4N_/",
        "refs/remotes/origin/I-123-slug_/P-456-ANA-G4N_/",
    ]


def test_resolve_partial_head_preserves_trailing_underscore_in_exec_id(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, str, str]] = []
    from sandbox_executor.flow import partial_head

    def _fake_failed_partial_head(repo_dir: str, branch_ref: str, exec_id: str) -> str | None:
        captured.append((repo_dir, branch_ref, exec_id))
        return None

    monkeypatch.setattr(partial_head, "failed_partial_head", _fake_failed_partial_head)
    fake_repo = SimpleNamespace(repo_dir="/tmp/repo")
    result = resolve_partial_head(
        fake_repo,
        "I-123-slug_/P-456-ANA-G4N_/E-789-ANA-G4N_/_",
        "a" * 40,
        "I-123-slug_/P-456-ANA-G4N_",
    )
    assert result.head is None
    assert captured == [
        ("/tmp/repo", "refs/remotes/origin/I-123-slug_/P-456-ANA-G4N_/E-789-ANA-G4N_/_", "E-789-ANA-G4N_")
    ]


def test_executor_branch_ref_helpers_and_calibrated_branch_name() -> None:
    assert plan_branch_prefix("I-123-slug_/P-456-ANA-G4N_/_") == "I-123-slug_/P-456-ANA-G4N_"
    assert (
        execution_branch_ref("I-123-slug_/P-456-ANA-G4N_/_", "E-789-ANA-G4N_")
        == "I-123-slug_/P-456-ANA-G4N_/E-789-ANA-G4N_/_"
    )
    assert fallback_intent_branch("I-123-slug_/P-456-ANA-G4N_/_") == "I-123-slug_/_"
    assert (
        _calibrated_branch_name("refs/remotes/origin/I-123-slug_/P-456-ANA-G4N_/E-789-ANA-G4N_/_")
        == "I-123-slug_/P-456-ANA-G4N_/E-789-ANA-G4N_/calibrated"
    )
