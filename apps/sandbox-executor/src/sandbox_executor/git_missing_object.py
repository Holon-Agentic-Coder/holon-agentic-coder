from __future__ import annotations

import re

_RESUME_MARK = "then resume the flow"
RESUME_ADVICE = f"restore it, for example by fetching from the remote, {_RESUME_MARK}"
# why: fetching from a remote that lacks the object cannot bring it back
_REMOTE_RESUME_ADVICE = f"restore it there, {_RESUME_MARK}"

_OBJECT_ID = r"(?P<object_id>[0-9a-f]{64}|[0-9a-f]{40})(?![0-9a-f])"
_REMOTE_LINE_START = "remote: "
# why: git prints these only when it needed an object it does not have; a name that resolves to nothing reads otherwise
_WORDS_BEFORE_THE_OBJECT_ID = (
    r"unable to read tree \(?",
    r"bad tree object ",
    r"could not read ",
    r"unable to read sha1 file of .+ \(",
    r"unable to read ",
    r"invalid object [0-7]+ ",
    r"cannot read '",
    r"not a tree object: ",
    r"could not parse commit ",
    r"unable to parse commit ",
    r"(?:git upload-pack|remote error: upload-pack): not our ref ",
)
_MISSING_OBJECT = re.compile(
    rf"(?:{_REMOTE_LINE_START})?(?:error|fatal): (?:{'|'.join(_WORDS_BEFORE_THE_OBJECT_ID)}){_OBJECT_ID}",
    re.IGNORECASE,
)
# why: a push prints its remote lines also when the object is missing locally, so they tell nothing about the side
_SAID_BY_THE_REMOTE_SIDE_UNLESS_PUSHING = ("git upload-pack: ", "remote error: ", "on the remote side")


def missing_object_note(object_id: str) -> str:
    return f"git object {object_id} is missing; {RESUME_ADVICE}"


def remote_missing_object_note(object_id: str) -> str:
    return f"git object {object_id} is missing in the remote repository; {_REMOTE_RESUME_ADVICE}"


def missing_object_id(error_text: str) -> str | None:
    # why: an inner runner already placed the note; placing it again would repeat it on every nesting level
    if _RESUME_MARK in error_text:
        return None
    for line in error_text.splitlines():
        match = _MISSING_OBJECT.match(line)
        if match:
            return match.group("object_id")
    return None


def is_missing_on_the_remote_side(subcommand: str | None, error_text: str, object_id: str) -> bool:
    # why: the destination of a clone holds only what the remote sent
    if subcommand == "clone":
        return True
    lines = error_text.splitlines()
    if any(line.startswith(_REMOTE_LINE_START) and object_id in line for line in lines):
        return True
    return subcommand != "push" and any(
        said in line for line in lines for said in _SAID_BY_THE_REMOTE_SIDE_UNLESS_PUSHING
    )
