# Plan Calibration Report: P-1797601010-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797600975-hac-recurring-finding-rules/P-1797601010-PIA-Q3AOM.md`](P-1797601010-PIA-Q3AOM.md)
- **Execution ID:** `E-1797601252-PIA-Q3AOM`
- **Execution Branch:** `I-1797600975-hac-recurring-finding-rules/P-1797601010-PIA-Q3AOM/E-1797601252-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797600975-hac-recurring-finding-rules/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T14:10:19.000Z`
- **Evaluated Commit SHA:** `53d2adebee5a2258b1089c14ed68cae9c364bcc2`
- **Base SHA:** `7bb01914fc01b1e58aebb50e5ae8c495fc433cf9`
- **Merge-Base SHA:** `7bb01914fc01b1e58aebb50e5ae8c495fc433cf9`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1294.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.93`             | `1.00`            | `0.07`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.60`             | `0.48`            | `4.12`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `36.78`            | `34.46`           | `2.32`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `36.78`            | `34.46`           | `2.32`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.93 - 1.00| = 0.07$
- **Entropy Error:** $|4.60 - 0.48| = 4.12$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.93 \times 45.0 + 0.5 \times 3.0 - 0.3 \times 4.60 - 14.00 + 8.81 = 36.78$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 3.0 - 0.3 \times 0.48 - 11.90 = 34.46$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 3.0 - 0.3 \times 0.48 - 11.90 = 34.46$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.32$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.5` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797601010-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.07$, $cost\_error = 2.10$). The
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
