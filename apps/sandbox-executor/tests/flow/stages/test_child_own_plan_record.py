from __future__ import annotations

from dataclasses import replace

import pytest
from sandbox_executor.entrypoint.targeted_test_mode import NO_TARGETED_TESTS_REASON, NOT_MEASURED
from sandbox_executor.flow.stages.child_parent_sync import _sync_and_retest_child

from tests.flow.decomposition_fakes import push_commit
from tests.flow.stages import test_child_parent_sync as child_sync_tests

ready = child_sync_tests.ready

CHILD = child_sync_tests.CHILD
PAYLOAD = child_sync_tests.PAYLOAD
OWN_PLAN = "plans/I-1-parent/P-2-agent-model/P-3-agent-model.md"
OWN_REPORT = "plans/I-1-parent/P-2-agent-model/P-3-agent-model_calibration.md"
OWN_RECORDS = {OWN_PLAN: "the plan of the child\n", OWN_REPORT: "the calibration of the child\n"}
NOTES = {"NOTES.md": "notes\n"}


@pytest.mark.parametrize(
    "files",
    [{**OWN_RECORDS, **child_sync_tests.RECORD_FILES}, OWN_RECORDS, {OWN_PLAN: "the plan of the child\n", **NOTES}],
    ids=["with-documentation-and-records", "the-two-alone", "plan-without-a-report"],
)
def test_a_child_of_its_own_records_goes_on_unmeasured_and_merges_only_the_classified_head(ready, files):
    child_sync_tests._change_the_child(ready, files)
    ready.entry["merge_error"], ready.entry["failed_tests"] = "stale", {"names": ["tests/test_a.py::test_a"]}

    gate = child_sync_tests._retest_that_selects_no_test(ready)

    synced = ready.reviews.gh.tips()[CHILD]
    note = f"not measured on the synced head {synced[:12]}: only documentation or record files changed"
    assert [call["request"] for call in ready.reviews.synced_tests.calls] == [{"targeted": (sorted(files), [])}]
    assert gate.error is None
    assert ready.entry["parent_sync_not_measured"] == note
    assert not {"parent_sync", "failed_tests", "merge_error"} & ready.entry.keys()
    assert any(line.endswith(f"Stage 3: sub-intent 'add-the-parser' {note}.") for line in ready.context.logs)
    assert child_sync_tests._retest_lines(ready) == [
        f"source parent_sync_targeted, test_mode=targeted, test_seconds=0.000, error {NO_TARGETED_TESTS_REASON}."
    ]
    later = push_commit(ready.origin, CHILD, {"src/late.py": "LATE = 1\n"})
    refused = gate.gh(child_sync_tests._merge_command(later), str(ready.host))
    assert (refused.returncode, ready.reviews.gh.merge_calls()) == (1, [])
    assert refused.stderr.endswith(f"the re-test after the parent sync found nothing to measure on '{synced}'")
    gate.gh(child_sync_tests._merge_command(synced), str(ready.host))
    assert ready.reviews.gh.merge_calls() == [child_sync_tests._merge_command(synced)]


@pytest.mark.parametrize(
    "other_file",
    [
        "plans/I-1-parent/P-2-agent-model/P-3-agent-model-2.md",
        "plans/I-1-parent/P-2-agent-model/P-3-agent-model-2_calibration.md",
        "plans/I-1-parent/P-2-agent-model.md",
        "plans/I-1-parent/P-2-agent-model_calibration.md",
        "plans/I-1-parent/P-9-other/P-3-agent-model.md",
        "docs/plans/I-1-parent/P-2-agent-model/P-3-agent-model.md",
        "src/without_a_test.py",
        "README.md",
        "docs/guide.md",
    ],
    ids=[
        "plan-of-a-suffixed-sibling",
        "report-of-a-suffixed-sibling",
        "plan-of-the-parent",
        "report-of-the-parent",
        "own-name-in-another-directory",
        "own-path-as-the-end-of-another",
        "source",
        "readme",
        "docs-page",
    ],
)
def test_a_file_beside_the_own_records_halts_the_child_and_is_the_only_file_named(ready, other_file):
    files = {**OWN_RECORDS, other_file: "changed\n"}
    child_sync_tests._change_the_child(ready, files)

    gate = child_sync_tests._retest_that_selects_no_test(ready)

    assert [call["request"] for call in ready.reviews.synced_tests.calls] == [{"targeted": (sorted(files), [])}]
    reason = f"no test was selected for the changed files {other_file}"
    child_sync_tests._assert_halted_as_not_measured(ready, gate, reason)


def test_a_selection_that_ran_without_a_result_halts_a_child_of_its_own_records_and_documentation(ready):
    files = {**OWN_RECORDS, **NOTES}
    child_sync_tests._change_the_child(ready, files)
    ready.context.targeted_review_tests = True
    ready.reviews.synced_tests.outcomes.append(replace(NOT_MEASURED, seconds=1.5))

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    assert [call["request"] for call in ready.reviews.synced_tests.calls] == [{"targeted": (sorted(files), [])}]
    reason = "the selected tests gave no result: none of them ran"
    child_sync_tests._assert_halted_as_not_measured(ready, gate, reason)


def test_a_child_of_its_own_records_outside_targeted_mode_runs_the_full_suite_and_records_the_pass(ready):
    child_sync_tests._change_the_child(ready, {**OWN_RECORDS, **NOTES})
    ready.context.targeted_review_tests = False

    gate = _sync_and_retest_child(ready.context, PAYLOAD, ready.entry)

    synced = ready.reviews.gh.tips()[CHILD]
    assert gate.error is None
    assert [call["request"] for call in ready.reviews.synced_tests.calls] == [{}]
    assert ready.entry["parent_sync"] == {"head": synced, "parent_tip": ready.parent_tip, "mode": "full"}
    assert "parent_sync_not_measured" not in ready.entry
