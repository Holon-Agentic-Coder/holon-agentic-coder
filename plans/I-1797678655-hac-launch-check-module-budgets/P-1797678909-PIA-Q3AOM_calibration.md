# Plan Calibration Report: P-1797678909-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797678655-hac-launch-check-module-budgets/P-1797678909-PIA-Q3AOM.md`](P-1797678909-PIA-Q3AOM.md)
- **Execution ID:** `E-1797679541-PIA-Q3AOM`
- **Execution Branch:** `I-1797678655-hac-launch-check-module-budgets/P-1797678909-PIA-Q3AOM/E-1797679541-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797678655-hac-launch-check-module-budgets/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T11:52:08.000Z`
- **Evaluated Commit SHA:** `cd000b8129c67ba2e775d85a1f829e76a73467c1`
- **Base SHA:** `1d438265c7eb3fb97a914ec3110ae50f7583079d`
- **Merge-Base SHA:** `491f00c9a71f283a0058f3489b92e92e46991c61`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `491f00c9a71f283a0058f3489b92e92e46991c61` with the target
  branch)
- **Execution Duration:** `865.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.20`             | `0.33`            | `2.87`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `16.00`            | `13.60`           | `2.40`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `34.95`            | `33.05`           | `1.90`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `34.95`            | `33.05`           | `1.90`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|3.20 - 0.33| = 2.87$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|16.00 - 13.60| = 2.40$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 45.0 + 0.5 \times 3.5 - 0.3 \times 3.20 - 16.00 + 13.26 = 34.95$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 3.5 - 0.3 \times 0.33 - 13.60 = 33.05$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 3.5 - 0.3 \times 0.33 - 13.60 = 33.05$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.90$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.0` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797678909-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 2.40$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `100.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- none

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
