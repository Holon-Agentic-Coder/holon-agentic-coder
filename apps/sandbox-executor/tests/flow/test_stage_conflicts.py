import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import sandbox_executor.flow.github.pr as pr_mod
import sandbox_executor.flow.stage_conflicts as conflicts_mod
import sandbox_executor.flow.target_probe as probe_mod
from sandbox_executor.flow import (
    REVIEW_GIT_ENV,
    ConflictResolutionError,
    check_and_resolve_stage_conflicts,
    reconcile_jsonl_ledger_conflict,
)
from sandbox_executor.flow.stage_conflict_resolution import (
    ConflictKind,
    classify_conflicts,
    resolve_classified_conflicts,
)
from sandbox_executor.flow.stage_conflicts import (
    ConflictDetection,
    _parse_porcelain_unmerged,
    _PredictedCodeConflictError,
    detect_stage_conflicts,
)

from tests.ledger_conflict_repos import FLOW_BRANCH, build_flow_repos, commit_on


class TestProactiveConflictAndReviewLoop:
    def test_review_git_env(self):
        assert REVIEW_GIT_ENV["GIT_AUTHOR_NAME"] == "Holon Review Loop Agent"
        assert REVIEW_GIT_ENV["GIT_AUTHOR_EMAIL"] == "review-loop-agent@holon-agentic-coder.com"
        assert REVIEW_GIT_ENV["GIT_COMMITTER_NAME"] == "Holon Review Loop Agent"
        assert REVIEW_GIT_ENV["GIT_COMMITTER_EMAIL"] == "review-loop-agent@holon-agentic-coder.com"

    def test_reconcile_jsonl_ledger_diff3_reset(self):
        content = (
            "<<<<<<< HEAD\n"
            '{"action_id": "ACT-001", "execution_id": "E-001", "outcome": "success", "status": "done"}\n'
            "||||||| merged common ancestors\n"
            '{"action_id": "ACT-001", "execution_id": "E-001", "outcome": "pending", "status": "open"}\n'
            "=======\n"
            '{"action_id": "ACT-002", "execution_id": "E-001", "outcome": "success", "status": "done"}\n'
            ">>>>>>> origin/main\n"
        )
        reconciled = reconcile_jsonl_ledger_conflict(content)
        lines = [json.loads(line) for line in reconciled.strip().splitlines() if line.strip()]
        action_ids = {r.get("action_id") for r in lines}
        assert "ACT-001" in action_ids
        assert "ACT-002" in action_ids

    def test_check_and_resolve_stage_conflicts_magicmock_safety(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        for module in (pr_mod, conflicts_mod):
            monkeypatch.setattr(
                module, "run_git", lambda *_args, **_kwargs: SimpleNamespace(stdout=object(), returncode=0)
            )

        res = check_and_resolve_stage_conflicts(str(tmp_path), target_branch="main", stage_name="test")
        assert res["conflicts_detected"] is False
        assert res["resolved"] is True

    def test_check_and_resolve_stage_conflicts_unresolvable_raises(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(
            conflicts_mod, "run_git", lambda *_args, **_kwargs: SimpleNamespace(stdout="UU src/main.py\n", returncode=0)
        )

        with pytest.raises(ConflictResolutionError, match="Unresolvable code conflicts"):
            check_and_resolve_stage_conflicts(str(tmp_path), target_branch="main", stage_name="test")


LEDGER = "holon-knowledge/ledger/executions.jsonl"
PLANS_LEDGER = "holon-knowledge/ledger/plans.jsonl"


class TestDetectStageConflicts:
    def test_porcelain_parsing_follows_renames_strips_quotes_and_drops_duplicates(self):
        stdout = 'UU src/a.py\nM  src/b.py\nAA "src/q x.py"\nUD old.py -> new.py\nUU src/a.py\n\nU\n'
        assert _parse_porcelain_unmerged(stdout) == ["src/a.py", "src/q x.py", "new.py"]

    def test_probe_is_skipped_when_files_are_unmerged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        probe_calls: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            conflicts_mod, "run_git", lambda *_args, **_kwargs: SimpleNamespace(stdout="UU src/a.py\n", returncode=0)
        )
        monkeypatch.setattr(
            conflicts_mod,
            "check_pr_mergeability",
            lambda *args, **_kwargs: probe_calls.append(args),
        )
        detection = detect_stage_conflicts(str(tmp_path), "main", "feature")
        assert probe_calls == []
        assert detection == ConflictDetection(["src/a.py"], frozenset(), "feature")

    def test_probe_is_skipped_without_a_branch(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        probe_calls: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            conflicts_mod, "run_git", lambda *_args, **_kwargs: SimpleNamespace(stdout="", returncode=0)
        )
        monkeypatch.setattr(
            conflicts_mod,
            "check_pr_mergeability",
            lambda *args, **_kwargs: probe_calls.append(args),
        )
        detection = detect_stage_conflicts(str(tmp_path), "main", None)
        assert probe_calls == []
        assert detection == ConflictDetection([], frozenset(), "")

    def test_probed_paths_then_conflict_marked_ledgers_are_appended(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        ledger = tmp_path / LEDGER
        ledger.parent.mkdir(parents=True)
        ledger.write_text('<<<<<<< HEAD\n{"a": 1}\n=======\n{"b": 2}\n>>>>>>> main\n', encoding="utf-8")
        merge_tree = f"0123abcd\0src/a.py\0{LEDGER}\0\0" + "1\0src/a.py\0CONFLICT (content): Merge in keep.md\0"
        git_results = iter([SimpleNamespace(stdout="", returncode=0)] * 3)
        merge_tree_calls: list[list[str]] = []

        def fake_merge_tree_git(args, **_kwargs):
            merge_tree_calls.append(list(args))
            return SimpleNamespace(stdout=merge_tree, returncode=1)

        monkeypatch.setattr(conflicts_mod, "run_git", lambda *_args, **_kwargs: next(git_results))
        monkeypatch.setattr(probe_mod, "run_git", fake_merge_tree_git)
        monkeypatch.setattr(
            conflicts_mod,
            "check_pr_mergeability",
            lambda *_args, **_kwargs: {"mergeable": "CONFLICTING"},
        )
        monkeypatch.setattr(conflicts_mod, "_resolve_branch_ref", lambda *_args, **_kwargs: "refs/heads/feature")
        detection = detect_stage_conflicts(str(tmp_path), "main", "feature")
        assert merge_tree_calls == [
            [
                "merge-tree",
                "--write-tree",
                "--name-only",
                "-z",
                "refs/heads/feature",
                "origin/main",
            ]
        ]
        assert detection.conflicting_files == ["src/a.py", LEDGER]
        assert detection.probed_files == frozenset({"src/a.py", LEDGER})

    def test_a_failed_merge_tree_probe_reports_no_paths(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        git_results = iter([SimpleNamespace(stdout="", returncode=0)] * 3)
        monkeypatch.setattr(conflicts_mod, "run_git", lambda *_args, **_kwargs: next(git_results))
        monkeypatch.setattr(probe_mod, "run_git", lambda *_args, **_kwargs: SimpleNamespace(stdout="", returncode=128))
        monkeypatch.setattr(
            conflicts_mod,
            "check_pr_mergeability",
            lambda *_args, **_kwargs: {"mergeable": "CONFLICTING"},
        )
        detection = detect_stage_conflicts(str(tmp_path), "main", "HEAD")
        assert detection.conflicting_files == []


class TestClassifyAndResolveConflicts:
    def test_classify_labels_code_ledgers_and_deferred_ledgers_in_order(self):
        detection = ConflictDetection(
            ["src\\a.py", "holon-knowledge\\ledger\\plans.jsonl", LEDGER], frozenset({LEDGER}), "feature"
        )
        assert classify_conflicts(detection) == [
            ("src\\a.py", ConflictKind.CODE),
            (PLANS_LEDGER, ConflictKind.LEDGER),
            (LEDGER, ConflictKind.DEFERRED_LEDGER),
        ]

    def test_a_probed_ledger_of_the_checkout_is_resolved_not_deferred(self):
        detection = ConflictDetection([LEDGER], frozenset({LEDGER}), "HEAD")
        assert classify_conflicts(detection) == [(LEDGER, ConflictKind.LEDGER)]

    def test_resolve_keeps_the_order_and_counts_a_missing_ledger_as_unresolved(self, tmp_path: Path):
        classified = [
            ("b.py", ConflictKind.CODE),
            (PLANS_LEDGER, ConflictKind.LEDGER),
            (LEDGER, ConflictKind.LEDGER),
            ("a.py", ConflictKind.CODE),
            ("holon-knowledge/ledger/intents.jsonl", ConflictKind.DEFERRED_LEDGER),
        ]
        held = tmp_path / PLANS_LEDGER
        held.parent.mkdir(parents=True)
        held.write_bytes(b'{"plan_id":"P-1"}\n')

        resolved, unresolved = resolve_classified_conflicts(str(tmp_path), classified)

        assert resolved == [PLANS_LEDGER]
        assert unresolved == ["b.py", LEDGER, "a.py"]
        assert held.read_bytes() == b'{"plan_id":"P-1"}\n'

    def test_the_stage_error_lists_unresolved_paths_in_detection_order(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        status = f"UU b.py\nUU {LEDGER}\nUU a.py\n"
        monkeypatch.setattr(
            conflicts_mod, "run_git", lambda *_args, **_kwargs: SimpleNamespace(stdout=status, returncode=0)
        )
        with pytest.raises(ConflictResolutionError) as raised:
            check_and_resolve_stage_conflicts(str(tmp_path), stage_name="plan")
        assert str(raised.value) == f"Unresolvable merge conflicts detected in stage 'plan': b.py, {LEDGER}, a.py"

    @pytest.mark.parametrize(
        ("files", "probed", "error_type"),
        [
            (["a.py", "b.py"], {"a.py", "b.py"}, _PredictedCodeConflictError),
            (["a.py", "b.py"], set(), ConflictResolutionError),
            (["a.py", "b.py"], {"a.py"}, ConflictResolutionError),
        ],
        ids=["probed-only", "unmerged", "probed-and-unmerged"],
    )
    def test_only_a_conflict_that_is_probed_everywhere_counts_as_predicted(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        files: list[str],
        probed: set[str],
        error_type: type[ConflictResolutionError],
    ):
        detection = ConflictDetection(files, frozenset(probed), "HEAD")
        monkeypatch.setattr(conflicts_mod, "detect_stage_conflicts", lambda *_args, **_kwargs: detection)

        with pytest.raises(ConflictResolutionError) as raised:
            check_and_resolve_stage_conflicts(str(tmp_path), stage_name="review")

        assert type(raised.value) is error_type
        assert str(raised.value) == "Unresolvable code conflicts detected in stage 'review': a.py, b.py"

    def test_a_probed_ledger_that_is_missing_is_no_predicted_code_conflict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        detection = ConflictDetection(["a.py", LEDGER], frozenset({"a.py", LEDGER}), "HEAD")
        monkeypatch.setattr(conflicts_mod, "detect_stage_conflicts", lambda *_args, **_kwargs: detection)

        with pytest.raises(ConflictResolutionError) as raised:
            check_and_resolve_stage_conflicts(str(tmp_path), stage_name="review")

        assert type(raised.value) is ConflictResolutionError


class TestMechanicalClassesInTheWrapper:
    def test_a_kb_timestamp_only_unmerged_file_is_resolved(self, tmp_path: Path):
        def entry(updated_at: str) -> str:
            return json.dumps({"title": "t", "updated_at": updated_at}, indent=2) + "\n"

        kb = "holon-knowledge/kb/entry.json"
        _, work = build_flow_repos(tmp_path, {kb: entry("1")})
        commit_on(work, "main", {kb: entry("3")}, "target")
        commit_on(work, FLOW_BRANCH, {kb: entry("2")}, "flow")
        subprocess.run(["git", "merge", "--no-ff", "--no-commit", "origin/main"], cwd=work, capture_output=True)

        result = check_and_resolve_stage_conflicts(str(work), stage_name="execute", branch=None)

        assert result["status"] == "resolved"
        assert result["resolved_paths"] == [{"path": kb, "class": "kb_timestamp_only"}]
        assert result["resolved_ledgers"] == []
        assert (work / kb).read_text(encoding="utf-8") == entry("3")
