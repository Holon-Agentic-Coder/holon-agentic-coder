# Plan Calibration Report: P-1798298088-ANA-G4N

- **Plan Reference:** [`plans/I-1798291822-hac-split-ci-test-jobs/P-1798298088-ANA-G4N.md`](P-1798298088-ANA-G4N.md)
- **Execution ID:** `E-1798298444-ANA-G4N`
- **Execution Branch:** `I-1798291822-hac-split-ci-test-jobs/P-1798298088-ANA-G4N/E-1798298444-ANA-G4N/_`
- **Intent Branch:** `I-1798291822-hac-split-ci-test-jobs/_`
- **Evaluating Agent:** `claude-agent/claude-fable-5-2`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-29T08:03:00.000Z`
- **Evaluated Commit SHA:** `0eda4791f114d205d1807a83a48acd054525b376`
- **Base SHA:** `36c50553976d3dd2cd7a03c8135e400313798b44`
- **Merge-Base SHA:** `36c50553976d3dd2cd7a03c8135e400313798b44`
- **Merged Commits:** `9`
- **Patch Size Base:** `target_merge_base` (merge-base `36c50553976d3dd2cd7a03c8135e400313798b44` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.74`             | `1.00`            | `0.26`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `18.34`            | `3.04`            | `15.30`                               | Moderate        | Overestimated Risk         |
| **Impact**                                         | `95.00`            | `95.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `32.00`            | `27.20`           | `4.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.50`            | `69.64`           | `11.14`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `58.50`            | `69.64`           | `11.14`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.74 - 1.00| = 0.26$
- **Entropy Error:** $|18.34 - 3.04| = 15.30$
- **Impact Error:** $|95.00 - 95.00| = 0.00$
- **Cost Error:** $|32.00 - 27.20| = 4.80$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.74 \times 95.0 + 0.5 \times 5.5 - 0.3 \times 18.34 - 32.00 + 22.96 = 58.50$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 95.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 27.20 = 69.64$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 95.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 27.20 = 69.64$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +11.14$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (40 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798298088-ANA-G4N` executed with minimal error ($p\_success\_error = 0.26$, $cost\_error = 4.80$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `82.9%`
- **Recall (changed files the touch set covered):** `72.5%`

Changed files outside the touch set:

- `apps/sandbox-executor/docs/hermetic_testing.md`
- `apps/sandbox-executor/src/sandbox_executor/flow/github/adapter.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/github/ci_head_checks.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/github/ci_shard_fold.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/fixed_run_failures.py`
- `apps/sandbox-executor/tests/flow/github/test_ci_shard_fold.py`
- `apps/sandbox-executor/tests/flow/review/test_fixed_run_failures.py`
- `apps/sandbox-executor/tests/test_ci_durations.py`
- `apps/sandbox-executor/tests/test_macos_relevance_wiring.py`
- `apps/sandbox-executor/tests/test_serial_order_isolation.py`
- `scripts/ci_merge_push_gate.py`

Declared entries the diff did not touch:

- `scripts/ci_timing_record.py`
- `scripts/ci_bookkeeping_gate.py`
- `apps/sandbox-executor/tests/test_ci_bookkeeping_chain.py`
- `apps/sandbox-executor/tests/ci_bookkeeping_fakes.py`
- `apps/sandbox-executor/tests/test_workflow_merge_group.py`
- `apps/sandbox-executor/tests/test_workflow_triggers.py`

---

## 6. Review Churn

- **Full reviews:** `3`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 56 changed file(s).

- Changed files checked: 56
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
