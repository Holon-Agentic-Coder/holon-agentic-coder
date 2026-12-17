# Plan Calibration Report: P-1797467419-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797467334-hac-timing-ceiling-advisory/P-1797467419-PIA-Q3AOM.md`](P-1797467419-PIA-Q3AOM.md)
- **Execution ID:** `E-1797468353-PIA-Q3AOM`
- **Execution Branch:** `I-1797467334-hac-timing-ceiling-advisory/P-1797467419-PIA-Q3AOM/E-1797468353-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797467334-hac-timing-ceiling-advisory/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T01:20:58.000Z`
- **Evaluated Commit SHA:** `412b6fa6b9ea3af56905d58bda3b198140a72005`
- **Base SHA:** `30fb816c6b52f8585e25d34677a62c64019a0c00`
- **Merge-Base SHA:** `30fb816c6b52f8585e25d34677a62c64019a0c00`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1176.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.00`             | `0.55`            | `5.45`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `16.00`            | `16.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.50`            | `8.92`            | `1.58`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `13.01`            | `8.67`            | `4.34`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `13.01`            | `8.67`            | `4.34`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|6.00 - 0.55| = 5.45$
- **Impact Error:** $|16.00 - 16.00| = 0.00$
- **Cost Error:** $|10.50 - 8.92| = 1.58$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 16.0 + 0.5 \times 3.5 - 0.3 \times 6.00 - 10.50 + 9.80 = 13.01$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 16.0 + 0.5 \times 3.5 - 0.3 \times 0.55 - 8.92 = 8.67$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 16.0 + 0.5 \times 3.5 - 0.3 \times 0.55 - 8.92 = 8.67$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.34$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.7` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797467419-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.58$). The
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
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
