# Plan Calibration Report: P-1798731248-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798731177-hac-whole-tree-tests-pre-push/P-1798731248-ANA-G4N.md`](P-1798731248-ANA-G4N.md)
- **Execution ID:** `E-1798731527-ANA-G4N`
- **Execution Branch:** `I-1798731177-hac-whole-tree-tests-pre-push/P-1798731248-ANA-G4N/E-1798731527-ANA-G4N/_`
- **Intent Branch:** `I-1798731177-hac-whole-tree-tests-pre-push/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-31T17:38:48.000Z`
- **Evaluated Commit SHA:** `67d30c51e29bbf347e65724e77435298fe047782`
- **Base SHA:** `0f67792052c94c79c6cbb416278751328f52d5d5`
- **Merge-Base SHA:** `0f67792052c94c79c6cbb416278751328f52d5d5`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `636,346`
- **Execution Duration:** `2237.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.72`             | `1.00`            | `0.28`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.40`            | `3.04`            | `8.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `6.50`             | `6.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `66.69`            | `65.04`           | `1.64`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `66.69`            | `65.04`           | `1.64`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.72 - 1.00| = 0.28$
- **Entropy Error:** $|11.40 - 3.04| = 8.36$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|6.50 - 6.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.72 \times 78.0 + 0.5 \times 6.5 - 0.3 \times 11.40 - 18.00 + 28.70 = 66.69$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 6.5 - 0.3 \times 3.04 - 15.30 = 65.04$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 6.5 - 0.3 \times 3.04 - 15.30 = 65.04$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.64$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (12 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798731248-ANA-G4N` executed with minimal error ($p\_success\_error = 0.28$, $cost\_error = 2.70$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `54.5%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/test_targeted_test_mode.py`
- `apps/sandbox-executor/tests/test_resolver_impacted_tests.py`
- `apps/sandbox-executor/tests/test_executor_test_measurement_seconds.py`
- `apps/sandbox-executor/tests/test_executor_test_run_entries.py`
- `apps/sandbox-executor/tests/review_loop_stubs.py`
- `apps/sandbox-executor/tests/executor_fixtures.py`
- `apps/sandbox-executor/tests/flow/review/test_targeted_review_tests.py`
- `apps/sandbox-executor/tests/flow/review/test_streaming_rules.py`
- `apps/sandbox-executor/tests/flow/review/test_consolidated_tree_verification.py`
- `apps/sandbox-executor/tests/flow/review/test_unlanded_pass_clears_names.py`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `1`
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
comment(s) across 17 changed file(s).

- Changed files checked: 17
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
