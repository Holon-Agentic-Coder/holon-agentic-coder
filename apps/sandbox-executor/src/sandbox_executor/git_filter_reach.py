from __future__ import annotations

import os
import re
from collections.abc import Sequence

from sandbox_executor.git_retry_record import RepositoryPlaces
from sandbox_executor.git_retry_state import (
    GitRead,
    SplitCommand,
    options_with_next_argument,
    positional_arguments,
    read_listing,
    resolve_long_option,
)

_DIFF_FILES_READ = ("diff-files", "--name-only", "-z")
_CHECK_ATTR_READ = ("check-attr", "-z", "filter", "--")
_CHECK_ATTR_FIELDS = 3
_BROAD_ADD_LONG_OPTIONS = frozenset({"--all", "--no-ignore-removal", "--update", "--renormalize"})
_BROAD_ADD_SHORT_OPTION = re.compile(r"-[A-Za-z]*[Au][A-Za-z]*")
_FORCE_ADD_SHORT_OPTION = re.compile(r"-[A-Za-z]*f[A-Za-z]*")
_PATHSPEC_FROM_FILE_OPTION = "--pathspec-from-file"


def _has_pathspec_from_file(subcommand: str, arguments: Sequence[str]) -> bool:
    for token, _ in options_with_next_argument(subcommand, arguments):
        option = token.partition("=")[0]
        if resolve_long_option(subcommand, option) == _PATHSPEC_FROM_FILE_OPTION:
            return True
    return False


def _add_flags(arguments: Sequence[str]) -> tuple[bool, bool]:
    is_broad = False
    is_forced = False
    for token, _ in options_with_next_argument("add", arguments):
        option, assigned, _ = token.partition("=")
        canonical = resolve_long_option("add", option)
        if not assigned and (
            canonical in _BROAD_ADD_LONG_OPTIONS or _BROAD_ADD_SHORT_OPTION.fullmatch(token) is not None
        ):
            is_broad = True
        if not assigned and (canonical == "--force" or _FORCE_ADD_SHORT_OPTION.fullmatch(token) is not None):
            is_forced = True
    return is_broad, is_forced


def _split_nul_paths(listing: str | None) -> set[str] | None:
    if listing is None:
        return None
    return set(filter(None, listing.split("\0")))


def _touched_paths_for_add(
    split: SplitCommand, way_up: str, read_after_failure: GitRead
) -> set[str] | None:
    pathspecs = positional_arguments("add", split.arguments)
    is_broad, is_forced = _add_flags(split.arguments)
    if not pathspecs or is_broad:
        # why: with -f and a whole-tree add, ignored files may also be staged and filtered
        if is_forced:
            return None
        root = way_up or "."
        args = ("ls-files", "--modified", "--others", "--exclude-standard", "--full-name", "-z", "--", root)
        return _split_nul_paths(read_listing(read_after_failure, split.global_options, args))
    args_list = ["ls-files", "--cached", "--modified", "--others", "--full-name", "-z"]
    if not is_forced:
        args_list.append("--exclude-standard")
    args_list.extend(["--", *pathspecs])
    return _split_nul_paths(read_listing(read_after_failure, split.global_options, args_list))


def _touched_paths(
    split: SplitCommand, way_up: str, read_after_failure: GitRead
) -> set[str] | None:
    if _has_pathspec_from_file(split.subcommand, split.arguments):
        return None
    modified = _split_nul_paths(read_listing(read_after_failure, split.global_options, _DIFF_FILES_READ))
    if modified is None:
        return None
    if split.subcommand == "add":
        added = _touched_paths_for_add(split, way_up, read_after_failure)
        return None if added is None else (modified | added)
    pathspecs = positional_arguments("commit", split.arguments)
    if not pathspecs:
        return modified
    named = _split_nul_paths(
        read_listing(
            read_after_failure,
            split.global_options,
            ("ls-files", "--cached", "--modified", "--full-name", "-z", "--", *pathspecs),
        )
    )
    return None if named is None else (modified | named)


def _matches_configured_filter(listing: str | None, expected_count: int, configured_filters: frozenset[str]) -> bool:
    if listing is None or not listing.endswith("\0"):
        return True
    fields = listing[:-1].split("\0")
    if len(fields) != expected_count * _CHECK_ATTR_FIELDS:
        return True
    for index in range(0, len(fields), _CHECK_ATTR_FIELDS):
        _, attr, value = fields[index : index + _CHECK_ATTR_FIELDS]
        if attr != "filter":
            return True
        if value in configured_filters:
            return True
    return False


def filter_could_run(
    split: SplitCommand,
    places: RepositoryPlaces,
    configured_filters: frozenset[str] | None,
    read_after_failure: GitRead,
) -> bool:
    if configured_filters is None:
        return True
    if not configured_filters or split.subcommand == "fetch":
        return False
    if split.subcommand not in ("add", "commit") or places.way_up_to_the_work_tree is None:
        return True
    touched = _touched_paths(split, places.way_up_to_the_work_tree, read_after_failure)
    if touched is None:
        return True
    if not touched:
        return False
    check_paths = [os.path.join(places.way_up_to_the_work_tree, path) for path in sorted(touched)]
    listing = read_listing(read_after_failure, split.global_options, (*_CHECK_ATTR_READ, *check_paths))
    return _matches_configured_filter(listing, len(check_paths), configured_filters)
