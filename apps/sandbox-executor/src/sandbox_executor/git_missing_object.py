from __future__ import annotations

import re

RESUME_ADVICE = "restore it, for example by fetching from the remote, then resume the flow"

_OBJECT_ID = r"(?P<object_id>[0-9a-f]{64}|[0-9a-f]{40})(?![0-9a-f])"
# why: git prints these only when it needed an object it does not have; a name that resolves to nothing reads otherwise
_WORDS_BEFORE_THE_OBJECT_ID = (
    r"unable to read tree \(?",
    r"bad tree object ",
    r"could not read ",
    r"unable to read sha1 file of .+ \(",
    r"unable to read ",
)
_MISSING_OBJECT = re.compile(rf"(?:{'|'.join(_WORDS_BEFORE_THE_OBJECT_ID)}){_OBJECT_ID}", re.IGNORECASE)


def missing_object_note(object_id: str) -> str:
    return f"git object {object_id} is missing; {RESUME_ADVICE}"


def missing_object_id(error_text: str) -> str | None:
    # why: an inner runner already placed the note; placing it again would repeat it on every nesting level
    if RESUME_ADVICE in error_text:
        return None
    for line in error_text.splitlines():
        match = _MISSING_OBJECT.search(line)
        if match:
            return match.group("object_id")
    return None
