# Plan Calibration Report: P-1797601344-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797601311-hac-exhausted-budget-clamped/P-1797601344-PIA-Q3AOM.md`](P-1797601344-PIA-Q3AOM.md)
- **Execution ID:** `E-1797601673-PIA-Q3AOM`
- **Execution Branch:** `I-1797601311-hac-exhausted-budget-clamped/P-1797601344-PIA-Q3AOM/E-1797601673-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797601311-hac-exhausted-budget-clamped/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T14:19:24.000Z`
- **Evaluated Commit SHA:** `263578490ae5b2a665e32f0f92f15c328d6d8f7f`
- **Base SHA:** `bcd11f8ec9a31c64e6c0f93aa25d21fceb30dcf4`
- **Merge-Base SHA:** `bcd11f8ec9a31c64e6c0f93aa25d21fceb30dcf4`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1398.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.95`             | `1.00`            | `0.05`                                | High (≤ 0.05)   | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.60`             | `0.25`            | `2.35`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `-0.67`            | `-6.47`           | `5.80`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `-0.67`            | `-6.47`           | `5.80`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.95 - 1.00| = 0.05$
- **Entropy Error:** $|2.60 - 0.25| = 2.35$
- **Impact Error:** $|4.00 - 4.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.95 \times 4.0 + 0.5 \times 3.0 - 0.3 \times 2.60 - 14.00 + 8.82 = -0.67$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 4.0 + 0.5 \times 3.0 - 0.3 \times 0.25 - 11.90 = -6.47$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 4.0 + 0.5 \times 3.0 - 0.3 \times 0.25 - 11.90 = -6.47$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.80$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.7` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797601344-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.05$, $cost\_error = 2.10$). The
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
