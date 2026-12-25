from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping

NEGATION_WORDS = frozenset(
    {
        *("no", "not", "never", "without", "nor", "neither", "don't", "doesn't", "mustn't", "cannot", "can't"),
        *("forbid", "forbids", "forbidden", "ban", "bans", "banned", "avoid"),
    }
)
PROTECTIVE_VERBS = frozenset(
    {
        *("remove", "removes", "removing", "removal", "delete", "deletes", "deleting", "deletion"),
        *("drop", "drops", "dropping", "edit", "edits", "editing", "change", "changes", "changing"),
        *("rewrite", "rewrites", "rewriting", "touch", "touches", "touching", "break", "breaks", "breaking"),
        *("modify", "modifies", "modifying", "modification", "modifications", "alter", "alters", "altering"),
        *("move", "moves", "moving", "rename", "renames", "renaming", "reformat", "reformats", "reformatting"),
        *("removed", "deleted", "dropped", "edited", "changed", "rewritten", "touched", "broken", "modified"),
        *("altered", "moved", "renamed", "reformatted", "mock", "mocks", "mocking", "mocked", "patch", "patches"),
        *("patching", "patched", "stub", "stubs", "stubbing", "stubbed", "fake", "fakes", "faking", "faked"),
    }
)
CREATING_VERBS = frozenset(
    {
        *("add", "adds", "adding", "introduce", "introduces", "introducing", "use", "uses", "using"),
        *("write", "writes", "writing", "insert", "inserts", "inserting", "include", "includes", "including"),
    }
)
PERMIT_CUES = frozenset({"may", "allow", "allows", "allowed", "permit", "permits", "permitted"})
SUBJECT_JOINERS = frozenset({"and"})
SPANNING_NEGATIONS = frozenset({"no", "nor", "neither"})
SUBJECT_COORDINATORS = frozenset({"or", "nor"})
PASSIVE_AUXILIARIES = frozenset({"is", "are", "was", "were", "be", "been", "being", "get", "gets", "got"})
PROTECTIVE_PARTICIPLES = frozenset(verb for verb in PROTECTIVE_VERBS if verb.endswith(("ed", "en")))
BAN_PARTICIPLES = frozenset({"forbidden", "banned"})
CREATED_PARTICIPLES = frozenset({"added", "introduced", "used", "written", "inserted", "included"})
SCOPE_COORDINATORS = frozenset({"and", "or"})
SCOPE_VERBS = (PROTECTIVE_VERBS - PROTECTIVE_PARTICIPLES) | CREATING_VERBS
PREDICATE_BREAKS = frozenset(
    {
        *("and", "when", "where", "if", "because", "since", "once", "until", "before", "after", "being"),
        *("in", "on", "at", "for", "of", "to", "from", "with", "by", "through", "into", "during", "within"),
    }
)
NEGATED_ADVERBS = frozenset({"ever", "even", "just", "also"})
ADVERB_SUFFIX = "ly"
VERBS_ENDING_LIKE_ADVERBS = frozenset({"apply", "reply", "supply", "rely", "imply", "comply", "multiply", "fly"})
SUBJECT_INTRODUCERS = frozenset({"let"})
SUBJECT_QUALIFIER_BREAKS = frozenset({"without"})
FRONTED_NEGATION_REACH = 1
INFINITIVE_MARKER = "to"
TYPOGRAPHIC_APOSTROPHE = chr(0x2019)
CONTEXT_WINDOW = 3
RELATIVE_MARKERS = frozenset({"that", "which", "who", "whose"})
SUBJECT_MENTION_NOUNS = frozenset({"script", "scripts"})
DIRECT_BAN_NEGATIONS = SPANNING_NEGATIONS | {"never"}

_SENTENCE_BREAK = re.compile(r"[.;:!?\n]+")
_CLAUSE_BREAK = re.compile(r",|\b(?:but|unless|except|while|although|whereas)\b")
_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")


def constraint_clauses(constraints: Iterable[str]) -> Iterator[list[str]]:
    for constraint in constraints:
        folded = constraint.casefold().replace(TYPOGRAPHIC_APOSTROPHE, "'")
        for sentence in _SENTENCE_BREAK.split(folded):
            for clause in _CLAUSE_BREAK.split(sentence):
                words = _WORD.findall(clause)
                if words:
                    yield words


def _word_after(words: list[str], position: int) -> str:
    following = words[position + 1 : position + 3]
    if following and following[0] == INFINITIVE_MARKER:
        following = following[1:]
    return following[0] if following else ""


def _is_negated_permit(words: list[str], position: int) -> bool:
    joiners = [index for index in range(position) if words[index] in SUBJECT_JOINERS]
    subject_start = joiners[-1] + 1 if joiners else 0
    # why: "or" stays inside a negated subject ("no unit or integration test may"), while "and" starts a fresh one.
    # why: a qualifier's "no" ("tests with no real clock may") leaves the permit standing; a fronted one does not.
    if any(
        words[index] in SPANNING_NEGATIONS
        and (index - subject_start <= FRONTED_NEGATION_REACH or words[index - 1] in SUBJECT_COORDINATORS)
        for index in range(subject_start, position)
    ):
        return True
    before = words[position - 1 : position] if position > subject_start else []
    governing = words[subject_start : subject_start + 1] + before + words[position + 1 : position + 2]
    return any(word in NEGATION_WORDS for word in governing)


def _head_after(words: list[str], position: int) -> int:
    index = position + 1
    while index < len(words):
        word = words[index]
        adverb = word in NEGATED_ADVERBS or (word.endswith(ADVERB_SUFFIX) and word not in VERBS_ENDING_LIKE_ADVERBS)
        if word != INFINITIVE_MARKER and not adverb:
            break
        index += 1
    return index


def _is_passive_participle(words: list[str], auxiliary: int) -> bool:
    head = _head_after(words, auxiliary)
    # why: chained auxiliaries ("are to be removed", "are being removed") still lead to the participle.
    while head < len(words) and words[head] in PASSIVE_AUXILIARIES:
        head = _head_after(words, head)
    return head < len(words) and words[head] in PROTECTIVE_VERBS


def _ends_predicate(words: list[str], index: int) -> bool:
    return index + 1 == len(words) or words[index + 1] in PREDICATE_BREAKS


def _subject_is_passive(words: list[str], start: int) -> bool:
    for index in range(start, len(words)):
        if words[index] in PREDICATE_BREAKS or words[index] in SUBJECT_QUALIFIER_BREAKS:
            return False
        if words[index] in PASSIVE_AUXILIARIES:
            return _is_passive_participle(words, index)
        # why: a participle ending the predicate guards without its auxiliary ("no existing comments removed"),
        # why: while one before a noun ("no sleeps or mocked clocks") only describes the object.
        if index > start and words[index] in PROTECTIVE_PARTICIPLES and _ends_predicate(words, index):
            return True
    return False


def _protects_existing(words: list[str], negation: int) -> bool:
    head = _head_after(words, negation)
    following = words[head] if head < len(words) else ""
    if following in PROTECTIVE_VERBS:
        return True
    if following in CREATING_VERBS:
        return False
    if following in PASSIVE_AUXILIARIES:
        return _is_passive_participle(words, head)
    # why: only a negated subject ("no existing comments are deleted") can carry a passive guard; a negated
    # why: active verb ("must not sleep if the clock is mocked") is itself the ban.
    if words[negation] in SPANNING_NEGATIONS:
        return _subject_is_passive(words, head)
    if following in SUBJECT_INTRODUCERS:
        return _subject_is_passive(words, head + 1)
    return False


def _negation_scopes(words: list[str], negations: list[int]) -> Iterator[list[str]]:
    for negation, end in zip(negations, [*negations[1:], len(words)], strict=True):
        # why: a coordinated verb ("do not remove comments or add sleeps") opens its own scope under the same
        # why: negation, while a noun negation ("no retries or stubbed sleeps") spans the whole phrase.
        cuts = []
        if words[negation] not in SPANNING_NEGATIONS:
            cuts = [
                index
                for index in range(negation + 1, end - 1)
                if words[index] in SCOPE_COORDINATORS and words[_head_after(words, index)] in SCOPE_VERBS
            ]
        bounds = zip([negation, *cuts], [*cuts, end], strict=True)
        scopes = [[words[negation], *words[start + 1 : stop]] for start, stop in bounds]
        heads = [_head_after(scope, 0) for scope in scopes]
        objects = [scope[head + 1 :] for scope, head in zip(scopes, heads, strict=True)]
        for index, (scope, head) in enumerate(zip(scopes, heads, strict=True)):
            # why: a bare creating verb ("never add or change sleeps") shares the object of the verb after it.
            if not objects[index] and head < len(scope) and scope[head] in CREATING_VERBS:
                scope = [*scope, *next((shared for shared in objects[index + 1 :] if shared), [])]
            yield scope


def _bans_prior_subject(words: list[str], negation: int) -> bool:
    head = _head_after(words, negation)
    while head < len(words) and words[head] in PASSIVE_AUXILIARIES:
        head = _head_after(words, head)
    if head == len(words) or words[head] in CREATED_PARTICIPLES:
        return True
    # why: only a ban participle ("sleeps are banned in tests") closes before a preposition; a bare "not" there
    # why: negates the qualifier ("comments are not in the touch set", "sleep only when not in ci").
    return words[negation] in BAN_PARTICIPLES and words[head] in PREDICATE_BREAKS


def _prior_subject(words: list[str], negations: list[int], negation: int) -> list[str]:
    earlier = [index for index in negations if index < negation]
    joiners = [index for index in range(negation) if words[index] in SUBJECT_JOINERS]
    start = max([*earlier, *joiners], default=-1) + 1
    subject = words[start:negation]
    # why: a protective subject ("removing existing comments is forbidden") guards the construct it names.
    return [] if not PROTECTIVE_VERBS.isdisjoint(subject) else subject


def banned_words(words: list[str]) -> list[str]:
    negations = [position for position, word in enumerate(words) if word in NEGATION_WORDS]
    if not negations:
        return []
    permits = [position for position, word in enumerate(words) if word in PERMIT_CUES]
    if permits:
        if _protects_existing(words, negations[0]) or any(not _is_negated_permit(words, p) for p in permits):
            return []
        return words
    banned = [
        word for scope in _negation_scopes(words, negations) if not _protects_existing(scope, 0) for word in scope[1:]
    ]
    # why: a negation closing its predicate ("sleeping is forbidden", "comments must not be added") bans its subject.
    for negation in negations:
        if _bans_prior_subject(words, negation):
            banned.extend(_prior_subject(words, negations, negation))
    return banned


def _phrase_starts(words: list[str], phrase: str) -> list[int]:
    parts = phrase.split()
    return [start for start in range(len(words) - len(parts) + 1) if words[start : start + len(parts)] == parts]


def _context_holds(
    words: list[str], subject: str, required_context: frozenset[str] | None, bare_subjects: frozenset[str]
) -> bool:
    if required_context is None:
        return True
    starts = _phrase_starts(words, subject)
    # why: a bare ban closing its predicate ("no shell", "no shell in tests") names the subject itself.
    if subject in bare_subjects and any(
        start > 0
        and words[start - 1] in DIRECT_BAN_NEGATIONS
        and _ends_predicate(words, start + len(subject.split()) - 1)
        for start in starts
    ):
        return True
    # why: a context word bound to the subject keeps "read files from the test environment" from naming env reads,
    # why: and a mention noun ("no new shell scripts to use in ci") makes the subject describe another noun.
    return any(
        not required_context.isdisjoint(_subject_window(words, start))
        for start in starts
        if _word_after(words, start + len(subject.split()) - 1) not in SUBJECT_MENTION_NOUNS
    )


def _subject_window(words: list[str], start: int) -> list[str]:
    low = max(start - CONTEXT_WINDOW, 0)
    high = min(start + CONTEXT_WINDOW + 1, len(words))
    # why: a relative clause ("no new shell scripts that run tests") describes another noun, not the subject.
    markers_before = [index for index in range(low, start) if words[index] in RELATIVE_MARKERS]
    markers_after = [index for index in range(start + 1, high) if words[index] in RELATIVE_MARKERS]
    low = markers_before[-1] + 1 if markers_before else low
    high = markers_after[0] if markers_after else high
    return words[low:high]


def negated_subject_classes(
    constraints: Iterable[str],
    subject_classes: Mapping[str, str],
    subject_contexts: Mapping[str, frozenset[str]],
    bare_subjects: frozenset[str] = frozenset(),
) -> set[str]:
    classes: set[str] = set()
    for words in constraint_clauses(constraints):
        banned = banned_words(words)
        classes.update(
            subject_class
            for subject, subject_class in subject_classes.items()
            if _phrase_starts(banned, subject)
            and _context_holds(words, subject, subject_contexts.get(subject), bare_subjects)
        )
    return classes
