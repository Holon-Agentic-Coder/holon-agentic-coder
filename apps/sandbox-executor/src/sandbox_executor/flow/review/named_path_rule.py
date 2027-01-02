from __future__ import annotations

import importlib
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

from sandbox_executor.acceptance_contract import CriterionVerdict
from sandbox_executor.flow.criterion_evidence import (
    _git_output,
    exists_at_head,
    file_exists_at_head,
    is_plain_repository_path,
    resolves_to_source_code_name,
    test_exists_at_head,
    tracked_paths_at_head,
)
from sandbox_executor.flow.review.acceptance_verdict import glob_matches_changed, path_matches_changed
from sandbox_executor.flow.review.asked_change_words import _criterion_asks_to_change

_KNOWN_EXTENSION = r"\.(?:py|md|json|toml|yaml|yml|sh)"
_CODE_SPAN_RE = re.compile(r"`[^`\n]+`")
_PAIRED_EMPHASIS_RE = re.compile(r"(?<![\w*/])(\*+)\b[^*]*(?<![\s*])\1(?!\*)")
_EMPHASIS_END_RE = re.compile(r"(?<![\s*_])(?:\*{3}|\*)(?![\w*/]|\.\w)")
_KNOWN_FILE_EXTENSIONS = frozenset(
    re.findall(
        r"\S+",
        "py pyi pyx pxd java kt kts scala groovy gradle cs fs vb rs c h cc cpp cxx hpp hxx go zig swift m mm nim v "
        "js jsx ts tsx mjs cjs html htm css scss sass less vue svelte rb php pl pm lua r jl ex exs erl hrl hs ml mli "
        "clj cljs sh bash zsh fish ps1 bat cmd proto graphql gql sql avro thrift capnp fbs json jsonl ndjson json5 "
        "jsonc yaml yml toml ini cfg conf env xml xsd xsl csv tsv parquet hcl tf tfvars nix dhall cue md markdown mdx "
        "rst txt adoc tex org dockerfile mk cmake bazel bzl lock patch diff svg png jpg jpeg gif webp ico pdf",
    )
)
_SAFE_STDLIB_MODULES = frozenset(
    re.findall(
        r"\S+",
        "argparse ast asyncio base64 bisect builtins collections contextlib copy csv dataclasses datetime decimal "
        "difflib enum errno fnmatch functools glob hashlib heapq html http importlib inspect io ipaddress itertools "
        "json logging math multiprocessing operator os pathlib pickle platform pprint queue random re secrets shlex "
        "shutil signal socket sqlite3 ssl stat string struct subprocess sys tempfile textwrap threading time tomllib "
        "traceback types typing urllib uuid warnings xml",
    )
)


@dataclass(frozen=True)
class _PathCheck:
    unmet: str | None = None
    undecided: str | None = None


@dataclass(frozen=True)
class _HeadFacts:
    paths_in_diff: tuple[str, ...]
    path_exists_at_head: Callable[[str], bool]
    tracked_paths_at_head: Callable[[], Iterable[str]]
    is_code_name: Callable[[str], bool]
    ignored_at_head: Callable[[str], bool]


def _is_stdlib_code_name(token: str) -> bool:
    left, dot, right = token.partition(".")
    if not (dot and left.isidentifier() and right.isidentifier() and left in _SAFE_STDLIB_MODULES):
        return False
    try:
        mod = sys.modules.get(left) or importlib.import_module(left)
    except ImportError:
        return False
    return hasattr(mod, right)


def _module_files(name: str) -> tuple[str, ...]:
    parts = name.split(".")
    if len(parts) < 2 or not all(part.isidentifier() for part in parts) or parts[-1].lower() in _KNOWN_FILE_EXTENSIONS:
        return ()
    module = "/".join(parts)
    return f"{module}.py", f"{module}/__init__.py"


def _is_pattern(name: str) -> bool:
    return "*" in name or "?" in name


def _is_bare_file_name(name: str) -> bool:
    return not name.endswith("/") and len(PurePosixPath(name).parts) == 1


def _fits_tracked_file(name: str, facts: _HeadFacts) -> bool:
    tracked = list(facts.tracked_paths_at_head())
    if _is_pattern(name):
        return glob_matches_changed(name, tracked)
    if _is_bare_file_name(name):
        return name in tracked or any(path_matches_changed(file, tracked) for file in _module_files(name))
    return any(path_matches_changed(path, tracked) for path in (name, f"{name}/"))


def _unquoted_text_after(pattern: str, criterion: str) -> str | None:
    # why: an asterisk in a code span is literal, so a pattern named only there cannot be emphasis
    unquoted_text = _CODE_SPAN_RE.sub("'", criterion)
    # why: the pattern has lost its backticks, but the text still holds each one that closes no code span
    found = re.search("`*".join(map(re.escape, pattern)), unquoted_text)
    return None if found is None else unquoted_text[found.end() :]


def _can_be_an_emphasised_missing_file(pattern: str, criterion: str, facts: _HeadFacts) -> bool:
    text_after = _unquoted_text_after(pattern, criterion)
    if text_after is None:
        return False
    name = pattern.lstrip("*")
    if name == pattern or name.startswith("/") or _is_pattern(name) or re.fullmatch(_KNOWN_EXTENSION, name):
        return False
    if _fits_tracked_file(name, facts):
        return False
    return (
        pattern.startswith("**")
        or path_matches_changed(name, list(facts.tracked_paths_at_head()))
        or _EMPHASIS_END_RE.search(_PAIRED_EMPHASIS_RE.sub("", text_after)) is not None
    )


def _is_lifted_without_the_diff(name: str, verdict: CriterionVerdict | None, facts: _HeadFacts) -> bool:
    plain = name.removeprefix("./")
    if verdict is None or not is_plain_repository_path(plain):
        return False
    if plain not in {listed.replace("`", "").removeprefix("./") for listed in verdict.not_asked_names}:
        return False
    if _criterion_asks_to_change(verdict.criterion, plain):
        return False
    if _can_be_an_emphasised_missing_file(plain, verdict.criterion, facts):
        return False
    if _fits_tracked_file(plain, facts):
        return True
    return not _is_pattern(plain) and not facts.path_exists_at_head(plain) and facts.ignored_at_head(plain)


def _is_lifted_by_run_only_path(name: str, verdict: CriterionVerdict | None, facts: _HeadFacts) -> bool:
    plain = name.removeprefix("./")
    return (
        verdict is not None
        and plain in {listed.removeprefix("./") for listed in verdict.run_only_paths}
        and facts.path_exists_at_head(plain)
    )


def _check_dotted_names(dotted_names: Sequence[str], verdict: CriterionVerdict | None, facts: _HeadFacts) -> _PathCheck:
    undecided: str | None = None
    for name in dotted_names:
        if path_matches_changed(name, list(facts.paths_in_diff)) or _is_lifted_by_run_only_path(name, verdict, facts):
            continue
        is_tracked = facts.path_exists_at_head(name.removeprefix("./"))
        if not is_tracked and (_is_stdlib_code_name(name) or facts.is_code_name(name)):
            continue
        if _is_lifted_without_the_diff(name, verdict, facts):
            continue
        if is_tracked or name.rpartition(".")[2].lower() in _KNOWN_FILE_EXTENSIONS:
            return _PathCheck(unmet=name)
        undecided = undecided or name
    return _PathCheck(undecided=undecided)


def _check_named_paths(
    names: Sequence[str], dotted_names: Sequence[str], verdict: CriterionVerdict | None, facts: _HeadFacts
) -> _PathCheck:
    in_diff = list(facts.paths_in_diff)
    for name in names:
        matches_changed = glob_matches_changed if _is_pattern(name) else path_matches_changed
        if not (
            matches_changed(name, in_diff)
            or (not _is_pattern(name) and _is_lifted_by_run_only_path(name, verdict, facts))
            or _is_lifted_without_the_diff(name, verdict, facts)
        ):
            return _PathCheck(unmet=name)
    return _check_dotted_names(dotted_names, verdict, facts)


def _ignore_files_at_head(repo_dir: str, head_sha: str, path: str) -> dict[str, str] | None:
    candidates = [str(parent / ".gitignore") for parent in PurePosixPath(path).parents]
    listed = _git_output(repo_dir, ["ls-tree", "-z", "--full-tree", head_sha, "--", *candidates])
    if listed is None:
        return None
    ignore_files: dict[str, str] = {}
    for row in filter(None, listed.split("\0")):
        described, _tab, name = row.partition("\t")
        mode, _kind, blob = described.split(" ")
        # why: git follows no symbolic link named .gitignore, so only a regular file holds ignore rules
        if not mode.startswith("100"):
            continue
        rules = _git_output(repo_dir, ["cat-file", "blob", blob])
        if rules is None:
            return None
        ignore_files[name] = rules
    return ignore_files


def _ignored_at_head(repo_dir: str, head_sha: str, path: str) -> bool:
    if not head_sha or head_sha.startswith("-") or not is_plain_repository_path(path):
        return False
    ignore_files = _ignore_files_at_head(repo_dir, head_sha, path)
    if not ignore_files:
        return False
    try:
        with tempfile.TemporaryDirectory(prefix="holon-ignore-rules-") as scratch:
            for name, rules in ignore_files.items():
                ignore_file = Path(scratch, name)
                ignore_file.parent.mkdir(parents=True, exist_ok=True)
                ignore_file.write_text(rules, encoding="utf-8")
            # why: an inherited GIT_DIR or GIT_WORK_TREE names another repository, and these options override both
            git_dir = f"--git-dir={scratch}/.git"
            if _git_output(scratch, [git_dir, "init", "-q", "--template="]) is None:
                return False
            asked = ["check-ignore", "-q", "--no-index", "--", f"./{path}"]
            without_host_rules = ["-c", "core.excludesFile=/dev/null"]
            return _git_output(scratch, [git_dir, f"--work-tree={scratch}", *without_host_rules, *asked]) is not None
    except OSError:
        return False


def _head_lookups(repo_dir: str, head_sha: str) -> dict[str, Any]:
    lookups: dict[str, Callable[..., Any]] = {
        "path_exists_at_head": exists_at_head,
        "file_exists_at_head": file_exists_at_head,
        "tracked_paths_at_head": tracked_paths_at_head,
        "test_exists_at_head": test_exists_at_head,
        "is_code_name": resolves_to_source_code_name,
        "ignored_at_head": _ignored_at_head,
    }
    return {name: partial(lookup, repo_dir, head_sha) for name, lookup in lookups.items()}
