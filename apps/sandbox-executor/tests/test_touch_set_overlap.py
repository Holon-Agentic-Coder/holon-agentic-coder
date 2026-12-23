from __future__ import annotations

import time
from collections.abc import Iterable

import pytest
from sandbox_executor.touch_set import TouchSet, TouchSetEntry
from sandbox_executor.touch_set_overlap import (
    TouchSetOnBase,
    broad_entries,
    changed_files_overlap,
    declared_overlap,
    expand_entry,
)

BASE = frozenset(
    {
        "src/app.py",
        "src/pkg/core.py",
        "docs/guide.md",
        "tests/test_old.py",
        "tests/flow/a/test_old.py",
        "apps/x/tests/test_old.py",
        "app/[id]/page.tsx",
        "src/a.py",
    }
)


def _overlap(own: Iterable[str], other: Iterable[str], base: frozenset[str] = BASE) -> list[str]:
    first, second = (TouchSet(tuple(map(TouchSetEntry, paths))) for paths in (own, other))
    overlap = declared_overlap(first, second, base)
    assert declared_overlap(second, first, base) == overlap
    return overlap


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("src/new.py", {"src/new.py"}),
        ("src/app.py", {"src/app.py"}),
        ("src/", {"src/app.py", "src/pkg/core.py", "src/a.py"}),
        ("tests/test_*.py", {"tests/test_old.py"}),
        ("tests/flow/**/test_*.py", {"tests/flow/a/test_old.py"}),
        ("lib/", set()),
        ("app/[id]/page.tsx", {"app/[id]/page.tsx"}),
        ("app/[new]/page.tsx", {"app/[new]/page.tsx"}),
        ("src/[ab].py", {"src/[ab].py", "src/a.py"}),
        # why: metadata paths never participate in overlap detection
        ("plans/P-1.md", set()),
        ("holon-knowledge/", set()),
    ],
)
def test_expand_entry(entry, expected):
    assert expand_entry(TouchSetEntry(entry), BASE) == frozenset(expected)


def test_self_overlap_is_the_union_of_the_expanded_entries():
    paths = ("docs/", "src/new.py")
    assert _overlap(paths, paths) == ["docs/guide.md", "src/new.py"]


@pytest.mark.parametrize(
    ("own", "other", "expected"),
    [
        (("src/new.py",), ("src/new.py",), ["src/new.py"]),
        (("src/app.py",), ("src/",), ["src/app.py"]),
        (("tests/test_*.py", "tests/flow/**/test_*.py"), ("tests/test_new.py", "tests/flow/b/test_new.py"), []),
        # why: folder entries expand only to base files, so a new file never overlaps a folder
        (("apps/x/tests/",), ("apps/x/tests/test_new.py",), []),
        (("apps/x/tests/",), ("apps/x/tests/test_old.py",), ["apps/x/tests/test_old.py"]),
        (("src/",), ("src/pkg/",), ["src/pkg/core.py"]),
        (("lib/",), ("lib/",), []),
        (("plans/",), ("plans/",), []),
    ],
)
def test_declared_overlap(own, other, expected):
    assert _overlap(own, other) == expected


def test_touch_set_on_base_overlaps_like_declared_overlap():
    own = TouchSetOnBase(TouchSet((TouchSetEntry("src/"), TouchSetEntry("src/new.py"))), BASE)
    other = TouchSet(tuple(map(TouchSetEntry, ("src/app.py", "src/new.py", "src/other_new.py"))))
    assert declared_overlap(own.touch_set, other, own.base_files, own.ratchets) == ["src/app.py", "src/new.py"]


@pytest.mark.parametrize(
    ("own", "changed", "expected"),
    [
        (("tests/test_*.py", "tests/flow/**/test_*.py"), ["tests/test_new.py", "tests/flow/a/test_new.py"], []),
        (("apps/x/tests/",), ["apps/x/tests/test_new.py"], []),
        (("apps/x/tests/",), ["apps/x/tests/test_old.py", "src/app.py"], ["apps/x/tests/test_old.py"]),
        (("src/new.py",), ["src/new.py"], ["src/new.py"]),
        (("app/[new]/page.tsx",), ["app/[new]/page.tsx"], ["app/[new]/page.tsx"]),
        (("src/",), ["./src/app.py", "src/app.py", "src/{a => pkg}/core.py"], ["src/app.py", "src/pkg/core.py"]),
        (("plans/",), ["plans/P-1.md"], []),
    ],
)
def test_changed_files_overlap(own, changed, expected):
    assert changed_files_overlap(TouchSet(tuple(map(TouchSetEntry, own))), changed, BASE) == expected


def test_broad_entries_lists_folders_and_globs_in_order():
    paths = ("docs/", "src/app.py", "tests/test_*.py", "app/[id]/page.tsx", "a?.py")
    assert broad_entries(TouchSet(tuple(map(TouchSetEntry, paths)))) == ["docs/", "tests/test_*.py", "a?.py"]
    assert broad_entries(TouchSet((TouchSetEntry("src/app.py"),))) == []


def test_expansion_against_a_large_base_is_fast():
    base = frozenset(f"pkg{n % 50}/sub{n % 7}/module_{n}.py" for n in range(5000))
    paths = ("pkg1/", "pkg2/**/*.py", "pkg*/sub3/module_1*.py", "pkg3/sub1/module_3.py")
    touch_set = TouchSet(tuple(map(TouchSetEntry, paths)))
    started = time.perf_counter()
    expanded = declared_overlap(touch_set, touch_set, base)
    assert time.perf_counter() - started < 1.0
    assert "pkg1/sub1/module_1.py" in expanded and "pkg3/sub1/module_3.py" in expanded


GENERATED_MAP = "apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json"
FLOW_LOADER = "apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.py"
BASE_WITH_GENERATED_MAP = frozenset({GENERATED_MAP, FLOW_LOADER})


def test_two_plans_touching_only_the_generated_map_do_not_overlap():
    assert _overlap([GENERATED_MAP], [GENERATED_MAP], BASE_WITH_GENERATED_MAP) == []


def test_a_flow_directory_entry_does_not_expand_to_the_generated_map():
    entry = TouchSetEntry("apps/sandbox-executor/src/sandbox_executor/flow/")
    assert expand_entry(entry, BASE_WITH_GENERATED_MAP) == frozenset({FLOW_LOADER})


def test_an_open_pull_request_changing_only_the_generated_map_does_not_overlap():
    touch_set = TouchSet((TouchSetEntry(GENERATED_MAP),))
    assert changed_files_overlap(touch_set, [GENERATED_MAP], BASE_WITH_GENERATED_MAP) == []


def test_the_flow_loader_next_to_the_generated_map_still_overlaps():
    assert _overlap([FLOW_LOADER], [FLOW_LOADER], BASE_WITH_GENERATED_MAP) == [FLOW_LOADER]
    touch_set = TouchSet((TouchSetEntry(FLOW_LOADER),))
    assert changed_files_overlap(touch_set, [FLOW_LOADER], BASE_WITH_GENERATED_MAP) == [FLOW_LOADER]
