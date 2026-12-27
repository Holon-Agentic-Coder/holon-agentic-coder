# 0001: In review acceptance gate

## Status

Accepted, amended 2026-12-23. The decision issue is #1406, and this record is written for #1928.

## Context

Partial pull requests, which met only some acceptance criteria of their card, had been moved to `In review` and merged
on 2026-12-14. The wording of the rule then changed more than once within a few days (see History), so it was unclear
which wording applied. The maintainer settled it on 2026-12-23.

## Decision

The three parts below are the decision in force.

### Entering In review

A card moves to `In review` when its flow reports the pull request ready, even when only some acceptance criteria are
met, provided every acceptance criterion has been verified against the pull request diff (each met one ticked with a
comment citing the pull request and head SHA), every unmet one is named with why this pull request cannot meet it and
where it will be delivered, and deliberate slices live on child cards (the parent keeps the full `## Acceptance`).
`Done` still requires every acceptance criterion ticked and verified, the change merged to `main` and CI green. The
coordinator, not the engine, moves the card to `In review`.

### Unmet-acceptance cards

A card labelled `unmet-acceptance` is placed at the very top of its project board column and picked up first, ahead of
every queued, resumed or new card, subject only to hard file-overlap or solo-ratchet constraints. The label marks only a
merged `Closes` pull request that did not deliver every acceptance criterion of its card (since 2026-12-18).

### Parent and child cards

A parent card is never closed while one of its acceptance criteria is undelivered. A deliberate partial slice is a child
card that holds its criteria verbatim.

## Consequences

- The maintainer has one view of everything that needs merging, and nothing partly met is hidden.
- `Done` stays strict, so no card finishes incomplete.
- Half-shipped work is picked up first.

This record states a decision. It claims no automated enforcement; issue #1929 tracks automated checks for it
separately.

## History

- On 2026-12-14, partial pull requests were moved to `In review` and merged.
- On 2026-12-15, an earlier wording held a partly met card back from `In review` and used spin-off cards; that wording
  is superseded.
- On 2026-12-17, the later rule, the one under "Entering In review", was set.
- On 2026-12-18, parent and child cards were introduced, and the `unmet-acceptance` label has had its present meaning
  since that date.
- On 2026-12-23, the maintainer decided that the rule of 2026-12-17 and the parent and child cards of 2026-12-18 win
  over the 2026-12-15 wording.
