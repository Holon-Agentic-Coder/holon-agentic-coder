# Calibration Report Carriage

Stage 5 writes one calibration report per plan, `plans/I-.../P-*_calibration.md`. The report records the commit it
evaluated in its `Evaluated Commit SHA` line. This page records where that report lives, which copy is the publication
source and which check stops a pull request from being reported ready over a report that describes a different head. The
stages and branches named here are defined in [git_flow.md](git_flow.md).

## Decision

- **The report stays carried on the execution branch.** Stage 5 commits it to the execution branch, so it is part of the
  pull request diff. The reviewers and the maintainer see it next to the change it measures, and it lands on the target
  branch with the merge.
- **The `/calibrated` branch remains the publication source for Stage 5.** Stage 5 builds the report there and
  fast-forwards the execution branch onto it. Nothing in this decision changes how Stage 5 publishes.
- **The terminal gate is the single check that keeps the carried copy honest.** At the merge boundary it refuses a
  carried report that no longer describes the pull request head. The human merge that follows is still the final gate
  ([safety.md](safety.md#5-human-review-is-the-final-gate)); the gate only makes sure the evidence in front of the
  maintainer belongs to the head they are asked to merge.

## What the gate checks

The terminal gate (`cli/commands/_flow_terminal_gate.py`) already refuses a pull request whose diff carries no
calibration report, with reason `calibration_report_missing`. When the diff does carry one, the gate now also looks
inside it (`cli/commands/_flow_terminal_gate_calibration.py`), after the report-in-diff check and before it reads the CI
checks:

1. It reads the report as committed at the pull request head, from the target worktree. The working tree file is never
   read.
2. It takes the recorded evaluated commit SHA from the report.
3. It applies the existing head-move rule, `head_move_since_calibration`, with the pull request's base branch.

A report is fresh when one of these holds:

- the recorded commit is the head (a recorded short SHA that is a prefix of the head counts);
- only calibration commits and ledger-only commits landed after the recorded commit;
- commits landed after it, but the pull request's own change is unchanged against the base branch, for example after a
  merge of the target branch that touched other files.

Everything else refuses with reason `calibration_report_stale`, and the gate fails closed:

- **Stale.** The pull request's own change moved after the recorded commit, the recorded commit is not an ancestor of
  the head, or the own change could not be compared. The cause names the report path, the short recorded SHA, the short
  head SHA and the head-move rule's reason.
- **Unreadable.** The report named in the diff cannot be read at the head. This includes a head that exists only on the
  remote and was never fetched into the target worktree: the refusal is the safe direction, and the cause names the
  head.
- **Unparsable.** The report has no `Evaluated Commit SHA` line the parser accepts.

The report line of a refusal still says `calibration report in head`, because the report is there; the cause after
`not ready:` says why it does not count.

**Which report is judged.** A combined pull request of a decomposed plan carries every child's report beside the
parent's own, and a child report records a child head. The gate therefore judges the report named
`<plan id>_calibration.md` for the plan of the execution branch, at its nested or its flat path, and does not judge
child reports. When the diff carries no report with that name, or the branch names no plan, every carried report is
judged and the first refusal wins.

## What to do on a refusal

Re-run Stage 5 for the execution branch, so the report is regenerated for the current head and committed on top of it:

- inside a flow, resume at Stage 5 with `holon flow <intent.json> --from-stage calibrate`;
- by hand, run `holon calibrate <execution_branch>`.

For an unreadable report, first make sure the pull request head is present in the target worktree (fetch the execution
branch), then run the flow again.

## Alternative considered

**Treating the `/calibrated` branch as the only source of the report**, with no copy on the execution branch. It was not
taken, for three reasons:

- The report would leave the pull request diff. A reviewer would have to fetch a second branch to see the evidence, and
  the existing `calibration_report_missing` check would lose its meaning.
- The report would need a separate step to reach the target branch at merge time, where today the merge carries it.
- Freshness would still have to be checked, only against a branch that is harder to see. A `/calibrated` branch can lag
  the execution branch just as a carried report can.

Carrying the report and checking it once at the merge boundary keeps one visible copy and one refusing check.

## Relation to the Stage 5 staleness warning

The "Calibration report is stale" pull request comment
([review_consensus.md](review_consensus.md#calibration-report-staleness)) is unchanged. It uses the same head-move rule
and warns earlier, while the flow is still running. The terminal gate refuses: a flow whose carried report is stale at
the terminal state is not reported ready, whether or not the warning was posted.
