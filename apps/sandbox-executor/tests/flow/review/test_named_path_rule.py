from __future__ import annotations

import tempfile
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sandbox_executor.acceptance_contract import MET, CriterionVerdict, normalised_criterion
from sandbox_executor.flow.review.acceptance_gate_rules import (
    NO_RECORD_REASON,
    RECORDED_MET_REASON,
    PullRequestEvidence,
    criterion_verdict,
)
from sandbox_executor.flow.review.acceptance_verdict import EMPTY_EVIDENCE_REASON
from sandbox_executor.flow.review.named_path_rule import _head_lookups, _ignored_at_head

from tests.flow.helpers import _git
from tests.repo_templates import shared_template

CHANGED = "src/feature.py"
TURNS = ".holon/observability/turns.jsonl"
MET_VERDICT = (True, RECORDED_MET_REASON)
TRACKED_FILES = {
    CHANGED: "VALUE = 1\n",
    "tasks.toml": "",
    ".github/workflows/release.yml": "on: push\n",
    "scripts/release.sh": "exit 0\n",
    "src/pkg/__init__.py": "",
    "src/pkg/runner.py": "LIMIT = 1\n",
    "src/pkg/runner_test.py": "",
    "src/pkg/cache/json.py": "SIZE = 1\n",
    "src/pkg/cache/csv.py": "SIZE = 1\n",
    "src/ledger/lock.py": "HELD = 1\n",
    "logs/kept.log": "kept\n",
}
IGNORE_FILES = {
    ".gitignore": ".holon/\nbuild/\n*.log\n!keep.log\n/local.json\n",
    "docs/.gitignore": "drafts.txt\n",
}
WORKING_TREE_RULES = "only-in-the-working-tree.json\n"


def _commit_files(repo: Path, files: dict[str, str]) -> str:
    for name, content in files.items():
        file = repo / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-q", "-m", "files")
    return _git(repo, "rev-parse", "HEAD")


def _build_rule_repo(root: Path) -> tuple[str, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    without_rules = _commit_files(repo, TRACKED_FILES)
    (repo / "linked").mkdir()
    (repo / "linked" / ".gitignore").symlink_to("rules.txt")
    head = _commit_files(repo, {**IGNORE_FILES, "linked/rules.txt": "secret.json\n"})
    (repo / ".gitignore").write_text(WORKING_TREE_RULES, encoding="utf-8")
    return without_rules, head


@pytest.fixture(scope="session")
def rule_repo(tmp_path_factory: pytest.TempPathFactory, hermetic_git_config: str) -> tuple[str, str, str]:
    root, (without_rules, head) = shared_template(tmp_path_factory, "named-path-rule-repo", _build_rule_repo)
    return str(root / "repo"), without_rules, head


def _judged(
    rule_repo: tuple[str, str], name: str, *listed: str, changed: tuple[str, ...] = (CHANGED,), **judged_otherwise: Any
) -> tuple[bool, str]:
    verdict = replace(
        CriterionVerdict(f"The gate handles `{name}` as before", MET, "ok", (CHANGED,), not_asked_names=listed),
        **judged_otherwise,
    )
    evidence = PullRequestEvidence(
        changed_paths=changed,
        ci_green=True,
        recorded={normalised_criterion(verdict.criterion): verdict},
        **_head_lookups(*rule_repo),
    )
    return criterion_verdict(verdict.criterion, False, evidence)


@pytest.mark.parametrize(
    "name",
    [
        ".github/workflows/release.yml",
        "./scripts/release.sh",
        "src/pkg/",
        "src/pkg",
        ".github/workflows",
        "pkg/runner.py",
        "tasks.toml",
        "./tasks.toml",
        "pkg.runner",
        "src.pkg",
        "src/pkg/*.py",
        "*.sh",
    ],
)
def test_a_name_that_fits_a_tracked_file_is_lifted_only_when_the_judge_lists_it(
    rule_repo: tuple[str, str, str], name: str
) -> None:
    repo_dir, _without_rules, head = rule_repo
    left_open = (False, f"open for a person: {name}")

    assert _judged((repo_dir, head), name, name) == MET_VERDICT
    assert _judged((repo_dir, head), name, f"`{name}`") == MET_VERDICT
    assert _judged((repo_dir, head), name) == left_open
    assert _judged((repo_dir, head), name, "scripts", "runner", "src/feature.py") == left_open


@pytest.mark.parametrize("pattern", ["*_test.py", "**/runner_t?st.py", "pkg/*_test.py", "src/*/runner_test.py"])
@pytest.mark.parametrize(
    "sentence",
    [
        "Every {} file passes",
        "The gate runs ({}, src/**).",
        "It reads {}, as before",
        "Every {} file **must** pass",
        "The {} files are **never** ticked",
        "Every {} file stays **unchanged**",
        "Every {} or test_* file",
        "Files {} or *.sh stay *sorted*[^1]",
    ],
)
def test_the_tail_of_a_listed_unquoted_pattern_is_no_name_of_its_own(
    rule_repo: tuple[str, str, str], pattern: str, sentence: str
) -> None:
    repo_dir, _without_rules, head = rule_repo
    judged = partial(_judged, (repo_dir, head), pattern, criterion=sentence.format(pattern))

    assert judged("*.sh", pattern) == MET_VERDICT
    assert judged("*.sh", f"`{pattern}`") == MET_VERDICT
    assert judged("*.sh") == (False, f"open for a person: {pattern}")


@pytest.mark.parametrize(
    ("pattern", "tail"), [("*_test.py", "_test.py"), ("pkg/*_test.py", "_test.py"), ("**/runner_t?st.py", "st.py")]
)
def test_the_tail_of_an_unlisted_unquoted_pattern_is_required_beside_the_pattern(
    rule_repo: tuple[str, str, str], pattern: str, tail: str
) -> None:
    repo_dir, _without_rules, head = rule_repo
    judged = partial(_judged, (repo_dir, head), pattern, criterion=f"Every {pattern} file is sorted")

    fits_the_pattern = partial(judged, changed=(CHANGED, "src/pkg/runner_test.py"))

    assert judged() == (False, f"open for a person: {pattern}")
    assert fits_the_pattern() == (False, f"open for a person: {tail}")
    assert fits_the_pattern(criterion=f"Sort {pattern} and _{pattern}_") == (False, f"open for a person: {tail}")


@pytest.mark.parametrize("pattern", ["*_spec.py", "**/absent_t?st.py", "docs/*_test.py"])
def test_a_listed_unquoted_pattern_that_fits_no_tracked_file_is_named_as_a_whole(
    rule_repo: tuple[str, str, str], pattern: str
) -> None:
    repo_dir, _without_rules, head = rule_repo

    judged = _judged((repo_dir, head), pattern, pattern, criterion=f"Every {pattern} file is sorted")

    assert judged == (False, f"open for a person: {pattern}")


@pytest.mark.parametrize(
    "criterion",
    [
        "**runner.py is changed**",
        "*runner.py is changed.*",
        "(**runner.py and src/feature.py**)",
        "**runner.py rejects empty input**[^1]",
        "**runner.py is changed**\u2014see the notes",
        "**runner.py is changed**:as before",
        "**runner.py is changed as is src/**",
    ],
)
def test_a_file_name_that_starts_an_emphasised_text_is_still_a_name_of_its_own(
    rule_repo: tuple[str, str, str], criterion: str
) -> None:
    repo_dir, _without_rules, head = rule_repo
    judged = partial(_judged, (repo_dir, head), "runner.py", criterion=criterion)

    assert judged(changed=(CHANGED, "src/other_runner.py")) == (False, "open for a person: runner.py")


@pytest.mark.parametrize(
    ("criterion", "listed"),
    [
        ("**runner.py is added in the root folder**", "**runner.py"),
        ("***unner.py** is added in the root folder*", "*unner.py"),
        ("*runner.py is added in the root folder*", "*runner.py"),
        ("*runner.py is added in the root folder", "*runner.py"),
        ("**unner.py is added**", "**unner.py"),
        ("*unner.py is added.*", "*unner.py"),
        ("*_test.py is added in the root folder*", "*_test.py"),
        ("*_test.py is **now** added to src/*", "*_test.py"),
        ("*_test.py is **added***", "*_test.py"),
        ("*_test.py is added beside `tasks.toml`*", "*_test.py"),
        ("**kg/cache.csv is added**", "**kg/cache.csv"),
        ("**`runner.py is added**", "**runner.py"),
        ("**runner.py` is added**", "**runner.py"),
        ("*`runner.py is added*", "*runner.py"),
        ("*`unner.py is added*", "*unner.py"),
        ("**``runner.py is added**", "**runner.py"),
        ("**`runner.py is added** beside\n`tasks.toml`", "**runner.py"),
    ],
)
def test_a_listed_missing_file_that_starts_an_emphasised_text_is_not_lifted_as_a_pattern(
    rule_repo: tuple[str, str, str], criterion: str, listed: str
) -> None:
    repo_dir, _without_rules, head = rule_repo

    judged = _judged((repo_dir, head), "", listed, "tasks.toml", criterion=criterion)

    assert judged == (False, f"open for a person: {listed}")


@pytest.mark.parametrize(
    ("criterion", "listed"),
    [
        ("**tasks.toml is read**", "**tasks.toml"),
        ("*pkg/runner.py is only run*", "*pkg/runner.py"),
        ("**src/pkg/*.py files are sorted**", "**src/pkg/*.py"),
        ("**.sh files are sorted**", "**.sh"),
        ("*.sh files are sorted*", "*.sh"),
        ("Every *_test.py and src/*.py file is sorted", "*_test.py"),
    ],
)
def test_a_listed_name_or_pattern_that_fits_tracked_files_is_lifted_beside_asterisks(
    rule_repo: tuple[str, str, str], criterion: str, listed: str
) -> None:
    repo_dir, _without_rules, head = rule_repo

    assert _judged((repo_dir, head), "", listed, "src/*.py", criterion=criterion) == MET_VERDICT


@pytest.mark.parametrize("pattern", ["*runner.py", "**runner.py", "**_test.py", "*unner.py"])
@pytest.mark.parametrize(
    "sentence", ["Every `{}` file is sorted", "*Every `{}` file is sorted*", "**`{}` files** are *sorted*"]
)
def test_a_listed_pattern_in_a_code_span_is_no_emphasised_file_name(
    rule_repo: tuple[str, str, str], pattern: str, sentence: str
) -> None:
    repo_dir, _without_rules, head = rule_repo
    judged = partial(_judged, (repo_dir, head), pattern, criterion=sentence.format(pattern))

    assert judged(pattern) == MET_VERDICT
    assert judged() == (False, f"open for a person: {pattern}")


@pytest.mark.parametrize(
    ("live", "recorded", "expected"),
    [
        ("**runner.py is added**", "`**runner.py` is added**", (False, "open for a person: **runner.py")),
        ("Every `*runner.py` file is sorted", "Every *runner.py file is sorted", MET_VERDICT),
        ("**runner.py is added** beside `**runner.py`", None, (False, "open for a person: **runner.py")),
    ],
    ids=["unquoted-after-the-record", "quoted-after-the-record", "quoted-and-unquoted"],
)
def test_the_code_spans_of_the_live_criterion_decide_what_is_an_emphasis(
    rule_repo: tuple[str, str, str], live: str, recorded: str | None, expected: tuple[bool, str]
) -> None:
    repo_dir, _without_rules, head = rule_repo
    listed = ("*runner.py", "**runner.py")
    verdict = CriterionVerdict(recorded or live, MET, "ok", (CHANGED,), not_asked_names=listed)
    evidence = PullRequestEvidence(
        changed_paths=(CHANGED,),
        ci_green=True,
        recorded={normalised_criterion(verdict.criterion): verdict},
        **_head_lookups(repo_dir, head),
    )

    assert criterion_verdict(live, False, evidence) == expected


@pytest.mark.parametrize("listed", ["**absent.py", "**runner.py"])
def test_a_listed_pattern_that_fits_no_tracked_file_does_not_settle_the_name_after_its_asterisks(
    rule_repo: tuple[str, str, str], listed: str
) -> None:
    repo_dir, _without_rules, head = rule_repo

    judged = _judged(
        (repo_dir, head), "", listed, changed=(CHANGED, "src/an_absent.py"), criterion="**absent.py is changed**"
    )

    assert judged == (False, "open for a person: absent.py")


@pytest.mark.parametrize(
    "name",
    [
        "src/absent.py",
        "install.sh",
        "release.yml",
        "runner.py",
        "./runner.py",
        "././runner.py",
        "10.0.0.0/8",
        "pkg.absent",
        "cache.json",
        "cache.csv",
        "ledger.lock",
        "ledger.LOCK",
        "docs/*.rst",
        "*.log.json",
        "../scripts/release.sh",
        "scripts/../scripts/release.sh",
    ],
)
def test_a_listed_name_that_fits_no_tracked_file_still_holds_the_criterion_back(
    rule_repo: tuple[str, str, str], name: str
) -> None:
    repo_dir, _without_rules, head = rule_repo

    met, reason = _judged((repo_dir, head), name, name)

    assert met is False and reason.startswith("open for a person: ")


def test_a_criterion_nobody_judged_still_names_the_file_missing_from_the_diff() -> None:
    unjudged = PullRequestEvidence(changed_paths=(CHANGED,), ci_green=True)

    assert criterion_verdict("Update `src/absent.py`", False, unjudged) == (
        False,
        "named file not in the diff: src/absent.py",
    )
    assert criterion_verdict(f"Update `{CHANGED}`", False, unjudged) == (False, NO_RECORD_REASON)


@pytest.mark.parametrize("run_only", [(), (TURNS,)], ids=["named", "named_and_run_only"])
def test_a_name_the_ignore_rules_exclude_is_lifted_only_when_the_judge_lists_it(
    rule_repo: tuple[str, str, str], run_only: tuple[str, ...]
) -> None:
    repo_dir, without_rules, head = rule_repo
    judged = partial(_judged, name=TURNS, run_only_paths=run_only, not_asked_names=(TURNS,))
    left_open = (False, f"open for a person: {TURNS}")

    assert judged((repo_dir, head)) == MET_VERDICT
    assert judged((repo_dir, head), not_asked_names=()) == left_open
    assert judged((repo_dir, without_rules)) == left_open
    assert judged((repo_dir, head), evidence=()) == (False, EMPTY_EVIDENCE_REASON)


def test_a_tracked_file_that_an_ignore_rule_matches_is_lifted_only_when_listed(
    rule_repo: tuple[str, str, str],
) -> None:
    repo_dir, _without_rules, head = rule_repo

    assert _ignored_at_head(repo_dir, head, "logs/kept.log") is True
    assert _judged((repo_dir, head), "logs/kept.log") == (False, "open for a person: logs/kept.log")
    assert _judged((repo_dir, head), "logs/kept.log", "logs/kept.log") == MET_VERDICT


@pytest.mark.parametrize(
    ("path", "ignored"),
    [
        (TURNS, True),
        ("run.log", True),
        ("deep/er/run.log", True),
        ("keep.log", False),
        ("build/out.json", True),
        ("sub/build/out.json", True),
        ("local.json", True),
        ("sub/local.json", False),
        ("docs/drafts.txt", True),
        ("docs/deep/drafts.txt", True),
        ("drafts.txt", False),
        ("linked/secret.json", False),
        (":(top)run.log", True),
        (":!run.json", False),
        ("-v.log", False),
        ("only-in-the-working-tree.json", False),
        ("../run.log", False),
        ("docs/../run.log", False),
        ("/run.log", False),
        ("", False),
    ],
)
def test_a_path_is_ignored_by_the_rules_of_the_head_commit_alone(
    rule_repo: tuple[str, str, str], path: str, ignored: bool
) -> None:
    repo_dir, without_rules, head = rule_repo

    assert _ignored_at_head(repo_dir, head, path) is ignored
    assert _ignored_at_head(repo_dir, without_rules, path) is False


@pytest.mark.parametrize("head", ["", "--all", "0" * 40], ids=["empty", "option", "unknown"])
def test_a_head_that_cannot_be_read_ignores_nothing(rule_repo: tuple[str, str, str], head: str) -> None:
    assert _ignored_at_head(rule_repo[0], head, "run.log") is False


def test_inherited_git_variables_do_not_lead_to_the_rules_of_the_working_tree(
    rule_repo: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir, _without_rules, head = rule_repo
    monkeypatch.setenv("GIT_DIR", f"{repo_dir}/.git")
    monkeypatch.setenv("GIT_WORK_TREE", repo_dir)

    assert _ignored_at_head(repo_dir, head, "run.log") is True
    assert _ignored_at_head(repo_dir, head, "only-in-the-working-tree.json") is False


def test_asking_the_ignore_rules_leaves_no_temporary_directory(
    rule_repo: tuple[str, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir, _without_rules, head = rule_repo
    created: list[str] = []
    in_tmp_path = partial(tempfile.mkdtemp, dir=str(tmp_path))

    def recorded_mkdtemp(suffix: str | None = None, prefix: str | None = None, _dir: str | None = None) -> str:
        created.append(in_tmp_path(suffix, prefix))
        return created[-1]

    monkeypatch.setattr(tempfile, "mkdtemp", recorded_mkdtemp)

    assert [_ignored_at_head(repo_dir, head, path) for path in ("run.log", "keep.log")] == [True, False]
    assert len(created) == 2 and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("criterion", "name"),
    [
        ("Add `.holon/settings.json`", ".holon/settings.json"),
        ("A new file .holon/settings.json is added", ".holon/settings.json"),
        ("Add `pkg/runner.py` in the root folder", "pkg/runner.py"),
        ("A new module `pkg.runner` is added", "pkg.runner"),
        ("Add `pkg/*_test.py` files", "pkg/*_test.py"),
        ("Update `scripts/release.sh`", "scripts/release.sh"),
        ("`tasks.toml` is updated", "tasks.toml"),
    ],
)
def test_a_listed_name_asked_to_change_is_not_lifted(
    rule_repo: tuple[str, str, str], criterion: str, name: str
) -> None:
    repo_dir, _without_rules, head = rule_repo

    assert _judged((repo_dir, head), name, name, criterion=criterion) == (False, f"open for a person: {name}")


@pytest.mark.parametrize(
    ("criterion", "name", "changed"),
    [
        (f"Each turn of the greeting adds a row to `{TURNS}`", TURNS, (CHANGED,)),
        ("When `scripts/release.sh` is changed, the gate runs", "scripts/release.sh", (CHANGED,)),
        ("A push to main starts `.github/workflows/release.yml`", ".github/workflows/release.yml", (CHANGED,)),
        ("Update `scripts/release.sh`", "scripts/release.sh", (CHANGED, "scripts/release.sh")),
    ],
)
def test_a_listed_name_only_mentioned_or_in_the_diff_stays_met(
    rule_repo: tuple[str, str, str], criterion: str, name: str, changed: tuple[str, ...]
) -> None:
    repo_dir, _without_rules, head = rule_repo

    assert _judged((repo_dir, head), name, name, changed=changed, criterion=criterion) == MET_VERDICT


def test_asked_wording_failure_cases_at_verdict_boundary(rule_repo: tuple[str, str, str]) -> None:
    repo_dir, _without_rules, head = rule_repo

    assert _judged(
        (repo_dir, head),
        "tasks.toml",
        "tasks.toml",
        criterion=f"Update `{CHANGED}` and `tasks.toml`",
    ) == (False, "open for a person: tasks.toml")
    assert _judged(
        (repo_dir, head),
        "scripts/release.sh",
        "scripts/release.sh",
        criterion="The gate reads `scripts/release.sh`. Update `scripts/release.sh`.",
    ) == (False, "open for a person: scripts/release.sh")
    assert (
        _judged(
            (repo_dir, head),
            "tasks.toml",
            "tasks.toml",
            criterion=f"Update `{CHANGED}`. The gate reads `tasks.toml`.",
        )
        == MET_VERDICT
    )


@pytest.mark.parametrize(
    ("criterion", "name"),
    [
        ("Each time `scripts/release.sh` is changed, the gate runs", "scripts/release.sh"),
        ("`scripts/release.sh` is updated by a command", "scripts/release.sh"),
        ("A new file `.holon/settings.json` is created by a run", ".holon/settings.json"),
        ("`scripts/release.sh` is updated at run time", "scripts/release.sh"),
        ("`scripts/release.sh` is not changed", "scripts/release.sh"),
        ("No new file `.holon/settings.json` is added", ".holon/settings.json"),
        ("The greeting has the format that `tasks.toml` reads", "tasks.toml"),
        ("The gate handles `tasks.toml` as before", "tasks.toml"),
    ],
)
def test_non_asking_wording_categories_keep_listed_name_met(
    rule_repo: tuple[str, str, str], criterion: str, name: str
) -> None:
    repo_dir, _without_rules, head = rule_repo

    assert _judged((repo_dir, head), name, name, criterion=criterion) == MET_VERDICT


@pytest.mark.parametrize(
    "criterion",
    [
        "Allow traffic from 10.0.0.0/8 alone",
        "Allow traffic from 10.0.0.0/8, and drop the rest",
        "Allow traffic from 10.0.0.0/8.",
        "Allow traffic from (10.0.0.0/8) alone",
        "Allow traffic from [10.0.0.0/8] alone",
        "Allow traffic from (10.0.0.0/8).",
        "Allow traffic from [10.0.0.0/8], and drop the rest",
    ],
)
def test_an_unquoted_ipv4_cidr_is_held_open_for_a_person(rule_repo: tuple[str, str, str], criterion: str) -> None:
    repo_dir, _without_rules, head = rule_repo

    assert _judged((repo_dir, head), "10.0.0.0/8", "10.0.0.0/8", criterion=criterion) == (
        False,
        "open for a person: 10.0.0.0/8",
    )
    assert _judged((repo_dir, head), "10.0.0.0/8", criterion=criterion) == (False, "open for a person: 10.0.0.0/8")


@pytest.mark.parametrize(
    "criterion",
    [
        "See https://example.com/docs/10.0.0.0/8 for details",
        "Created on 2026/01/02 for the release",
        "At least 3/4 of requests succeed",
        "Requires version 1.2.3 or 1.2.3.4",
        "Connects to 10.0.0.1 alone",
        "Supports read/write mode",
        "Rejects out of range 256.0.0.0/8 and 10.0.0.0/33",
    ],
)
def test_non_cidr_tokens_are_not_taken_for_names(rule_repo: tuple[str, str, str], criterion: str) -> None:
    repo_dir, _without_rules, head = rule_repo

    assert _judged((repo_dir, head), "", criterion=criterion) == MET_VERDICT
