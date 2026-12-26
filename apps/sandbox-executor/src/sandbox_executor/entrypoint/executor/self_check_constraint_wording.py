from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping

NEGATION_WORDS = frozenset(
    {
        *("no", "not", "never", "without", "nor", "neither", "don't", "doesn't", "mustn't", "cannot", "can't"),
        *("forbid", "forbids", "forbidden", "ban", "bans", "banned", "avoid"),
    }
)
TYPOGRAPHIC_APOSTROPHE = chr(0x2019)

_SENTENCE_BREAK = re.compile(r"[.;:!?\n]+")
_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")


def constraint_sentences(constraints: Iterable[str]) -> Iterator[set[str]]:
    for constraint in constraints:
        folded = constraint.casefold().replace(TYPOGRAPHIC_APOSTROPHE, "'")
        for sentence in _SENTENCE_BREAK.split(folded):
            words = set(_WORD.findall(sentence))
            if words:
                yield words


def negated_subject_classes(constraints: Iterable[str], subject_classes: Mapping[str, str]) -> set[str]:
    classes: set[str] = set()
    for words in constraint_sentences(constraints):
        if words & NEGATION_WORDS:
            classes.update(subject_class for word, subject_class in subject_classes.items() if word in words)
    return classes
