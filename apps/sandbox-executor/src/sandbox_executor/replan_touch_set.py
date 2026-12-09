from __future__ import annotations

import re

from sandbox_executor.touch_set import normalise_touch_path

_VIOLATED_FILES_START = "changed files outside its touch set: "
_VIOLATED_FILES_END = ". Re-plan attempt"
# why: a local copy of the new-file marker rule keeps this leaf importing only the touch-set module
_NEW_PREFIX_RE = re.compile(r"^new:\s*", re.IGNORECASE)
_NEW_SUFFIX_RE = re.compile(r"\s+\(new\)$", re.IGNORECASE)


def violated_files_in_feedback(feedback: str) -> list[str]:
    _before, start_phrase, after_start = feedback.partition(_VIOLATED_FILES_START)
    joined_files, end_phrase, _after = after_start.partition(_VIOLATED_FILES_END)
    if not start_phrase or not end_phrase:
        return []
    normalised_files = (normalise_touch_path(piece) for piece in joined_files.split(", "))
    return [path for path in normalised_files if path]


def _scope_file_paths(intent_scope: object) -> frozenset[str]:
    if not isinstance(intent_scope, list):
        return frozenset()
    unmarked_entries = (
        _NEW_SUFFIX_RE.sub("", _NEW_PREFIX_RE.sub("", entry.strip()))
        for entry in intent_scope
        if isinstance(entry, str)
    )
    return frozenset(path for path in map(normalise_touch_path, unmarked_entries) if path)


def scope_files_to_keep(intent_scope: object, feedback: str) -> list[str]:
    scope_files = _scope_file_paths(intent_scope)
    return list(dict.fromkeys(path for path in violated_files_in_feedback(feedback) if path in scope_files))
