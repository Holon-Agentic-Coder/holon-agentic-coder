from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Sequence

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
    r"could not read object ",
    r"could not read ",
    r"unable to read sha1 file of .+ \(",
    r"unable to read blob object ",
    r"unable to read ",
    r"invalid object [0-7]+ ",
    r"cannot read blob ",
    r"cannot read '",
    r"could not parse commit ",
    r"unable to parse commit ",
    r"missing (?:blob|tree|commit|tag) object '",
    r"'.+': unable to read ",
)
# why: git says these also of an id it was handed, so they tell of a missing object only when the caller typed none
_WORDS_ALSO_ECHOING_A_TYPED_ID = (
    r"bad object ",
    r".*trying to write ref '.+' with nonexistent object ",
    r"(?:git upload-pack|remote error: upload-pack): not our ref ",
)
# why: git says these also of an existing blob named where it needs a tree, as archive HEAD:a.txt does; one local
# why: read tells the two apart, and none does for a remote, whose line with the second wording gets no note
_LOCAL_WORDS_ALSO_SAID_OF_A_BLOB = (r"unable to read tree \(?", r"not a tree object: ")
_ERROR_LINE = rf"(?:error|fatal): (?:%s){_OBJECT_ID}"
_SAID_ON_EITHER_SIDE = rf"(?:{_REMOTE_LINE_START})?{_ERROR_LINE}"
_MISSING_OBJECT = re.compile(_SAID_ON_EITHER_SIDE % "|".join(_WORDS_BEFORE_THE_OBJECT_ID), re.IGNORECASE)
_ECHOING_A_TYPED_ID = re.compile(_SAID_ON_EITHER_SIDE % "|".join(_WORDS_ALSO_ECHOING_A_TYPED_ID), re.IGNORECASE)
_ALSO_SAID_OF_A_BLOB = re.compile(_ERROR_LINE % "|".join(_LOCAL_WORDS_ALSO_SAID_OF_A_BLOB), re.IGNORECASE)
# why: a quiet verify exits 0 only when the name peels to a blob that exists; a missing object and a commit exit 1
BLOB_READ = ("rev-parse", "--verify", "-q")
_PEELED_TO_A_BLOB = "^{blob}"
# why: a push prints its remote lines also when the object is missing locally, so they tell nothing about the side
_SAID_BY_THE_REMOTE_SIDE_UNLESS_PUSHING = ("git upload-pack: ", "remote error: ", "on the remote side")

LocalRead = Callable[[Sequence[str]], "subprocess.CompletedProcess[str] | None"]


def missing_object_note(object_id: str) -> str:
    return f"git object {object_id} is missing; {RESUME_ADVICE}"


def remote_missing_object_note(object_id: str) -> str:
    return f"git object {object_id} is missing in the remote repository; {_REMOTE_RESUME_ADVICE}"


def _is_an_existing_blob(read: LocalRead | None, object_id: str) -> bool:
    answer = read([*BLOB_READ, f"{object_id}{_PEELED_TO_A_BLOB}"]) if read is not None else None
    return answer is not None and answer.returncode == 0


def _is_typed(object_id: str, typed_by_the_caller: Sequence[str] | None) -> bool:
    if typed_by_the_caller is None:
        return True
    return any(object_id.lower() in typed.lower() for typed in typed_by_the_caller)


def _missing_object_named_by(
    line: str, typed_by_the_caller: Sequence[str] | None, read: LocalRead | None
) -> str | None:
    also_said_of_a_blob = _ALSO_SAID_OF_A_BLOB.match(line)
    if also_said_of_a_blob:
        object_id = also_said_of_a_blob["object_id"]
        return None if _is_an_existing_blob(read, object_id) else object_id
    echoing_a_typed_id = _ECHOING_A_TYPED_ID.match(line)
    if echoing_a_typed_id:
        object_id = echoing_a_typed_id["object_id"]
        return None if _is_typed(object_id, typed_by_the_caller) else object_id
    said = _MISSING_OBJECT.match(line)
    return said["object_id"] if said else None


def missing_object_id(
    error_text: str, typed_by_the_caller: Sequence[str] | None = None, read: LocalRead | None = None
) -> str | None:
    # why: an inner runner already placed the note; placing it again would repeat it on every nesting level
    if _RESUME_MARK in error_text:
        return None
    for line in error_text.splitlines():
        object_id = _missing_object_named_by(line, typed_by_the_caller, read)
        if object_id is not None:
            return object_id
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
