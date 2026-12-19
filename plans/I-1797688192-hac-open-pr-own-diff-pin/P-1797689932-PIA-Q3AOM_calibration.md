# Plan Calibration Report: P-1797689932-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797688192-hac-open-pr-own-diff-pin/P-1797689932-PIA-Q3AOM.md`](P-1797689932-PIA-Q3AOM.md)
- **Execution ID:** `E-1797690117-PIA-Q3AOM`
- **Execution Branch:** `I-1797688192-hac-open-pr-own-diff-pin/P-1797689932-PIA-Q3AOM/E-1797690117-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797688192-hac-open-pr-own-diff-pin/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T14:42:39.000Z`
- **Evaluated Commit SHA:** `5aeaab3b116166fd5e7e40ddbb616f4d15b1a4a7`
- **Base SHA:** `0ea2c13e1153117b789048590ef4caeeb1c61a31`
- **Merge-Base SHA:** `0ea2c13e1153117b789048590ef4caeeb1c61a31`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `0ea2c13e1153117b789048590ef4caeeb1c61a31` with the target
  branch)
- **Execution Duration:** `583.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.77`             | `1.00`            | `0.23`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.40`             | `0.19`            | `3.21`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `21.00`            | `17.85`           | `3.15`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `20.83`            | `23.34`           | `2.51`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `20.83`            | `23.34`           | `2.51`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.77 - 1.00| = 0.23$
- **Entropy Error:** $|3.40 - 0.19| = 3.21$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|21.00 - 17.85| = 3.15$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.77 \times 40.0 + 0.5 \times 2.5 - 0.3 \times 3.40 - 21.00 + 10.80 = 20.83$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 2.5 - 0.3 \times 0.19 - 17.85 = 23.34$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 2.5 - 0.3 \times 0.19 - 17.85 = 23.34$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.51$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.5` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797689932-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.23$, $cost\_error = 3.15$). The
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
