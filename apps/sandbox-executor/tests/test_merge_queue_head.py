from __future__ import annotations

import email.message
import json
import re
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from scripts.ci_bookkeeping_chain import Decision
from scripts.merge_queue_head import (
    BUILDING_STATES,
    GRAPHQL_URL,
    RUN_RULES,
    SKIP_RULES,
    SKIP_SENTENCE,
    QueueEntry,
    QueueFacts,
    decide,
    facts_from,
    fetch_entries,
    judge,
    main,
    parse_entries,
)
from tests.test_ci_bookkeeping_wiring import GATE_JOB_KEY, README, REPO_ROOT, WORKFLOWS, job_lines

OWN_SHA = "a" * 40
LATER_SHA = "b" * 40
EARLIER_SHA = "c" * 40
SENTINEL_TOKEN = "ghs_SENTINELTOKEN0000"
ACTION_FILE = REPO_ROOT / ".github" / "actions" / "macos-relevance-gate" / "action.yml"
QUEUE_STEP = "    - name: merge queue head (decide)\n"
COMBINED_OUTPUT = "    value: ${{ steps.decide.outputs.skip == 'true' || steps.queue_head.outputs.skip == 'true' }}\n"
GATE_PERMISSIONS = ["    permissions:", "      contents: read", "      actions: read", "      pull-requests: read"]
MERGE_GROUP_PAYLOAD = {"merge_group": {"head_sha": OWN_SHA, "base_ref": "refs/heads/main"}}


def queue_answer(nodes: object) -> dict[str, object]:
    return {"data": {"repository": {"mergeQueue": {"entries": {"nodes": nodes}}}}}


class RecordingOpener:
    def __init__(self, answer: bytes = b"", error: BaseException | None = None) -> None:
        self.answer = answer
        self.error = error
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request) -> bytes:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.answer


def queue_bytes(*nodes: dict[str, object]) -> bytes:
    return json.dumps(queue_answer(list(nodes))).encode("utf-8")


def node(position: int, state: str, oid: str | None) -> dict[str, object]:
    return {"position": position, "state": state, "headCommit": None if oid is None else {"oid": oid}}


def merge_group_facts(token: str = SENTINEL_TOKEN, event_name: str = "merge_group") -> QueueFacts:
    return QueueFacts(event_name, "octo/repo", OWN_SHA, "main", token)


def test_the_last_built_entry_is_the_head_of_the_window() -> None:
    entries = (QueueEntry(1, "MERGEABLE", EARLIER_SHA), QueueEntry(2, "AWAITING_CHECKS", OWN_SHA))

    assert decide(OWN_SHA, entries) == Decision(False, "head-of-window", "entry 2")


@pytest.mark.parametrize("state", sorted(BUILDING_STATES))
def test_a_later_building_entry_skips_and_names_both_positions(state: str) -> None:
    entries = (
        QueueEntry(1, "AWAITING_CHECKS", OWN_SHA),
        QueueEntry(2, "AWAITING_CHECKS", EARLIER_SHA),
        QueueEntry(3, state, LATER_SHA),
    )

    assert decide(OWN_SHA, entries) == Decision(
        True, "later-entry-building", f"entry 1 is in the tree of entry 3 ({state})"
    )


@pytest.mark.parametrize("state", ["QUEUED", "UNMERGEABLE", "LOCKED"])
def test_a_later_entry_that_is_not_building_does_not_skip(state: str) -> None:
    entries = (QueueEntry(1, "AWAITING_CHECKS", OWN_SHA), QueueEntry(2, state, None))

    assert decide(OWN_SHA, entries) == Decision(False, "head-of-window", "entry 1")


def test_only_earlier_building_entries_leave_the_entry_at_the_head() -> None:
    entries = (QueueEntry(1, "MERGEABLE", EARLIER_SHA), QueueEntry(2, "AWAITING_CHECKS", LATER_SHA))
    entries += (QueueEntry(3, "AWAITING_CHECKS", OWN_SHA),)

    assert decide(OWN_SHA, entries).rule == "head-of-window"


@pytest.mark.parametrize(
    "entries",
    [
        (),
        (QueueEntry(1, "AWAITING_CHECKS", LATER_SHA),),
        (QueueEntry(1, "QUEUED", None), QueueEntry(2, "AWAITING_CHECKS", LATER_SHA)),
    ],
)
def test_a_missing_entry_runs_the_legs(entries: tuple[QueueEntry, ...]) -> None:
    assert decide(OWN_SHA, entries) == Decision(False, "entry-not-found", OWN_SHA)


def test_a_well_formed_answer_parses_with_a_null_head_commit() -> None:
    answer = queue_answer(
        [
            {"position": 1, "state": "AWAITING_CHECKS", "headCommit": {"oid": OWN_SHA}},
            {"position": 2, "state": "QUEUED", "headCommit": None},
        ]
    )

    assert parse_entries(answer) == (QueueEntry(1, "AWAITING_CHECKS", OWN_SHA), QueueEntry(2, "QUEUED", None))


@pytest.mark.parametrize(
    "answer",
    [
        [],
        {"errors": [{"type": "FORBIDDEN"}]},
        {"data": None},
        {"data": {"repository": {"mergeQueue": None}}},
        queue_answer({}),
        queue_answer(["not a node"]),
        queue_answer([{"position": "1", "state": "QUEUED", "headCommit": None}]),
        queue_answer([{"position": True, "state": "QUEUED", "headCommit": None}]),
        queue_answer([{"position": 1, "headCommit": None}]),
        queue_answer([{"position": 1, "state": "QUEUED", "headCommit": OWN_SHA}]),
        queue_answer([{"position": 1, "state": "QUEUED", "headCommit": {"oid": 7}}]),
    ],
)
def test_a_refused_or_malformed_answer_is_an_error(answer: object) -> None:
    with pytest.raises(ValueError):
        parse_entries(answer)


def test_the_rule_sets_are_disjoint_and_ordered() -> None:
    assert RUN_RULES == ("not-merge-group", "head-of-window", "entry-not-found", "lookup-failed")
    assert SKIP_RULES == ("later-entry-building",)
    assert not set(RUN_RULES) & set(SKIP_RULES)


def test_facts_come_from_the_merge_group_payload_and_strip_the_branch_ref() -> None:
    environ = {
        "GITHUB_EVENT_NAME": "merge_group",
        "GITHUB_REPOSITORY": "octo/repo",
        "GITHUB_TOKEN": SENTINEL_TOKEN,
        "GITHUB_SHA": LATER_SHA,
    }
    payload: dict[str, object] = {"merge_group": {"head_sha": OWN_SHA, "base_ref": "refs/heads/release/refs/heads/x"}}

    assert facts_from(environ, payload) == QueueFacts(
        "merge_group", "octo/repo", OWN_SHA, "release/refs/heads/x", SENTINEL_TOKEN
    )


def test_the_head_sha_falls_back_to_github_sha() -> None:
    payload: dict[str, object] = {"merge_group": {"head_sha": 7, "base_ref": "main"}}

    facts = facts_from({"GITHUB_SHA": OWN_SHA}, payload)

    assert (facts.head_sha, facts.branch, facts.token) == (OWN_SHA, "main", "")


def test_the_token_is_not_part_of_the_facts_repr() -> None:
    assert SENTINEL_TOKEN not in repr(merge_group_facts())


def test_the_lookup_posts_one_graphql_query_with_the_token_in_the_unredirected_header() -> None:
    opener = RecordingOpener(queue_bytes(node(1, "AWAITING_CHECKS", OWN_SHA)))

    assert fetch_entries(merge_group_facts(), opener) == (QueueEntry(1, "AWAITING_CHECKS", OWN_SHA),)
    [request] = opener.requests
    assert isinstance(request.data, bytes)
    body = json.loads(request.data)
    assert request.full_url == GRAPHQL_URL
    assert request.get_method() == "POST"
    assert SENTINEL_TOKEN not in request.full_url
    assert request.unredirected_hdrs["Authorization"] == f"Bearer {SENTINEL_TOKEN}"
    assert "Authorization" not in request.headers
    assert body["variables"] == {"owner": "octo", "name": "repo", "branch": "main"}
    assert "mergeQueue(branch:" in body["query"] and "entries(first: 100)" in body["query"]
    assert SENTINEL_TOKEN not in body["query"]


def forbidden() -> urllib.error.HTTPError:
    return urllib.error.HTTPError(GRAPHQL_URL, 403, "Forbidden", email.message.Message(), None)


@pytest.mark.parametrize(
    ("opener", "error_class"),
    [
        (RecordingOpener(error=urllib.error.URLError("unreachable")), "URLError"),
        (RecordingOpener(error=forbidden()), "HTTPError"),
        (RecordingOpener(error=TimeoutError()), "TimeoutError"),
        (RecordingOpener(b"not json"), "JSONDecodeError"),
        (RecordingOpener(b'{"errors": [{"type": "FORBIDDEN"}]}'), "ValueError"),
        (RecordingOpener(b'{"data": {"repository": null}}'), "ValueError"),
    ],
)
def test_every_lookup_failure_runs_the_legs(opener: RecordingOpener, error_class: str) -> None:
    assert judge(merge_group_facts(), opener) == Decision(False, "lookup-failed", error_class)


def test_a_missing_token_runs_the_legs_without_a_request() -> None:
    opener = RecordingOpener(queue_bytes())

    assert judge(merge_group_facts(token=""), opener) == Decision(False, "lookup-failed", "ValueError")
    assert opener.requests == []


@pytest.mark.parametrize("event_name", ["push", "pull_request", "schedule", "workflow_dispatch"])
def test_other_events_run_the_legs_without_a_lookup(event_name: str) -> None:
    opener = RecordingOpener(queue_bytes())

    assert judge(merge_group_facts(event_name=event_name), opener) == Decision(False, "not-merge-group", event_name)
    assert opener.requests == []


def gate_environ(tmp_path: Path, payload: object) -> dict[str, str]:
    event = tmp_path / "event.json"
    event.write_text(json.dumps(payload), encoding="utf-8")
    return {
        "GITHUB_EVENT_NAME": "merge_group",
        "GITHUB_REPOSITORY": "octo/repo",
        "GITHUB_TOKEN": SENTINEL_TOKEN,
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }


def gate_output(environ: dict[str, str]) -> str:
    return Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8")


def test_main_writes_a_skip_when_a_later_entry_builds(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = gate_environ(tmp_path, MERGE_GROUP_PAYLOAD)
    opener = RecordingOpener(queue_bytes(node(1, "AWAITING_CHECKS", OWN_SHA), node(2, "MERGEABLE", LATER_SHA)))

    assert main(environ, opener) == 0
    captured = capsys.readouterr()
    assert gate_output(environ) == "skip=true\n"
    assert captured.out.splitlines() == [
        "merge-queue-head: skip (later-entry-building): entry 1 is in the tree of entry 2 (MERGEABLE)",
        SKIP_SENTENCE,
    ]
    assert SENTINEL_TOKEN not in captured.out + captured.err


def test_main_writes_a_run_at_the_head_of_the_window(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = gate_environ(tmp_path, MERGE_GROUP_PAYLOAD)
    opener = RecordingOpener(queue_bytes(node(1, "MERGEABLE", EARLIER_SHA), node(2, "AWAITING_CHECKS", OWN_SHA)))

    assert main(environ, opener) == 0
    captured = capsys.readouterr()
    assert gate_output(environ) == "skip=false\n"
    assert captured.out.splitlines() == ["merge-queue-head: run (head-of-window): entry 2"]
    assert SENTINEL_TOKEN not in captured.out + captured.err


def test_main_runs_the_legs_when_the_opener_breaks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = gate_environ(tmp_path, MERGE_GROUP_PAYLOAD)

    assert main(environ, RecordingOpener(error=RuntimeError(SENTINEL_TOKEN))) == 0
    captured = capsys.readouterr()
    assert gate_output(environ) == "skip=false\n"
    assert captured.out.splitlines() == ["merge-queue-head: run (lookup-failed): RuntimeError"]
    assert SENTINEL_TOKEN not in captured.out + captured.err


def test_main_runs_the_legs_without_an_event_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    environ = gate_environ(tmp_path, {})
    environ["GITHUB_EVENT_PATH"] = str(tmp_path / "missing.json")
    opener = RecordingOpener(queue_bytes(node(1, "AWAITING_CHECKS", LATER_SHA)))

    assert main(environ, opener) == 0
    captured = capsys.readouterr()
    assert gate_output(environ) == "skip=false\n"
    assert SENTINEL_TOKEN not in captured.out + captured.err


def exit_while_judging(*_: object) -> Decision:
    raise SystemExit(2)


def test_main_runs_the_legs_when_judging_itself_breaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    environ = gate_environ(tmp_path, MERGE_GROUP_PAYLOAD)
    monkeypatch.setattr("scripts.merge_queue_head.judge", exit_while_judging)

    assert main(environ, RecordingOpener(queue_bytes())) == 0
    assert gate_output(environ) == "skip=false\n"
    assert capsys.readouterr().out.splitlines() == ["merge-queue-head: run (lookup-failed): SystemExit"]


def queue_step_text() -> str:
    return ACTION_FILE.read_text(encoding="utf-8").partition(QUEUE_STEP)[2]


def test_the_queue_step_runs_only_in_the_merge_queue_with_the_workflow_token() -> None:
    step = queue_step_text()

    assert "      id: queue_head\n" in step
    assert "      if: github.event_name == 'merge_group'\n" in step
    assert "      env:\n        GITHUB_TOKEN: ${{ github.token }}\n" in step
    assert "        if ! python3 -m scripts.merge_queue_head; then\n" in step
    assert "::warning::" in step
    assert '          echo "skip=false" >> "${GITHUB_OUTPUT}"\n' in step


def test_the_queue_step_script_interpolates_nothing() -> None:
    text = ACTION_FILE.read_text(encoding="utf-8")
    script = queue_step_text().partition("      run: |\n")[2]

    assert script
    assert "${{" not in script
    assert text.count("github.token") == 1
    assert "GITHUB_TOKEN: ${{ github.token }}" in text


def test_the_action_ors_the_queue_head_into_its_skip_output() -> None:
    assert COMBINED_OUTPUT in ACTION_FILE.read_text(encoding="utf-8")


@pytest.mark.parametrize("workflow", ["make.yml", "test-unit.yml"])
def test_both_gate_jobs_grant_exactly_three_read_permissions(workflow: str) -> None:
    lines = job_lines((WORKFLOWS / workflow).read_text(encoding="utf-8"), GATE_JOB_KEY)
    start = lines.index("    permissions:")

    assert lines[start : start + 4] == GATE_PERMISSIONS
    assert not lines[start + 4].startswith("      ")


def test_readme_documents_the_merge_queue_head_and_every_rule_it_prints() -> None:
    text = README.read_text(encoding="utf-8")
    section = text.partition("\n## Merge Queue Head\n")[2].partition("\n## ")[0]

    assert section, "the README has the section about the merge queue head"
    assert text.index("## macOS Relevance Gate") < text.index("## Merge Queue Head")
    assert text.index("## Merge Queue Head") < text.index("## CI Timing Regression Gate")
    assert "`scripts/merge_queue_head.py`" in section
    assert re.findall(r"^- `([a-z-]+)`: ", section, flags=re.MULTILINE) == [*RUN_RULES, *SKIP_RULES]
    assert "ALLGREEN" in section and "HEADGREEN" in section
    assert "### Accepted risk" in section
    assert "daily scheduled" in section


def test_readme_composite_action_entry_names_the_queue_script_token_and_permissions() -> None:
    actions = README.read_text(encoding="utf-8").partition("\n## Composite Actions\n")[2]
    entry = actions.partition("- `.github/actions/macos-relevance-gate/action.yml`: ")[2].partition("\n- `")[0]

    assert "`scripts/merge_queue_head.py`" in entry
    assert "`GITHUB_TOKEN`" in entry
    assert "`pull-requests: read`" in entry
