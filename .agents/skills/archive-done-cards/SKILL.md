---
name: archive-done-cards
description: Go through the Holon-Agentic-Coder GitHub project board (org project 2), make sure every card in the Done column has its acceptance criteria ticked, and archive the cards that are actually done. Invoke as /archive-done-cards.
---

# archive-done-cards

Board: https://github.com/orgs/Holon-Agentic-Coder/projects/2/views/1
(`gh project ... 2 --owner Holon-Agentic-Coder`; requires `gh auth` with the `project` scope.)

## Steps

1. List items:
   `gh project item-list 2 --owner Holon-Agentic-Coder --limit 500 --format json > /tmp/items.json`
   Keep items whose `status == "Done"` (keep `id` = PVTI_..., `content.repository`, `content.number`).
2. For each Done card, inspect the issue:
   `gh issue view N -R <repo> --json state,stateReason,body`
   and find its PRs (`gh api repos/<repo>/issues/N/timeline`, cross-referenced PRs; `gh pr view` for merged state).
3. Tick acceptance criteria: if the issue is CLOSED with reason COMPLETED and its PR(s) are merged,
   change every unchecked `- [ ]` in the body to `- [x]`:
   `gh issue view N -R <repo> --json body --jq .body | sed 's/^\(\s*\)- \[ \]/\1- [x]/' > b.md && gh issue edit N -R <repo> --body-file b.md`
   Only tick when the work is verifiably merged. Never tick for cards that are not really done.
4. A card is **archivable** when it is in Done and either:
   - **actually done**: issue CLOSED as COMPLETED, linked PR(s) merged, no unchecked criteria after step 3; or
   - **not planned**: issue CLOSED as NOT_PLANNED (e.g. superseded, struck-through criteria). Do not tick its criteria.
   Do NOT archive cards whose issue is still open or whose work is unmerged. Report those and, if wrong, suggest moving them to the right column.
5. Archive actually-done and not-planned cards:
   `gh project item-archive 2 --owner Holon-Agentic-Coder --id PVTI_...`
6. Report: ticked cards, archived cards (done vs not planned), and Done cards left alone with the reason.
