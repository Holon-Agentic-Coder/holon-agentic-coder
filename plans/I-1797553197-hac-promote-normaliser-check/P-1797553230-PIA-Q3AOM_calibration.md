# Plan Calibration Report: P-1797553230-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797553197-hac-promote-normaliser-check/P-1797553230-PIA-Q3AOM.md`](P-1797553230-PIA-Q3AOM.md)
- **Execution ID:** `E-1797553634-PIA-Q3AOM`
- **Execution Branch:** `I-1797553197-hac-promote-normaliser-check/P-1797553230-PIA-Q3AOM/E-1797553634-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797553197-hac-promote-normaliser-check/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T00:54:53.000Z`
- **Evaluated Commit SHA:** `f238631d3832ed55e7900b21cd15a5007dbefa75`
- **Base SHA:** `0a165d4bca8d334382c0f59cb682555aa3f96fab`
- **Merge-Base SHA:** `0a165d4bca8d334382c0f59cb682555aa3f96fab`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `0a165d4bca8d334382c0f59cb682555aa3f96fab` with the target
  branch)
- **Execution Duration:** `751.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.40`             | `0.28`            | `5.12`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `24.00`            | `24.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.50`            | `13.17`           | `2.33`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `14.28`            | `12.25`           | `2.03`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `14.28`            | `12.25`           | `2.03`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|5.40 - 0.28| = 5.12$
- **Impact Error:** $|24.00 - 24.00| = 0.00$
- **Cost Error:** $|15.50 - 13.17| = 2.33$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 5.40 - 15.50 + 7.82 = 14.28$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 0.28 - 13.17 = 12.25$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 0.28 - 13.17 = 12.25$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.03$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.8` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797553230-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 2.33$). The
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
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
