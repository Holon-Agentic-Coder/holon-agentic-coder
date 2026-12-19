# Plan Calibration Report: P-1797685025-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797681951-hac-dry-run-keeps-checkpoint/P-1797685025-PIA-Q3AOM.md`](P-1797685025-PIA-Q3AOM.md)
- **Execution ID:** `E-1797685244-PIA-Q3AOM`
- **Execution Branch:** `I-1797681951-hac-dry-run-keeps-checkpoint/P-1797685025-PIA-Q3AOM/E-1797685244-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797681951-hac-dry-run-keeps-checkpoint/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T13:40:06.000Z`
- **Evaluated Commit SHA:** `b5f95be67e99ff2d53ccbc156787d0e80d5613fa`
- **Base SHA:** `5f82b7ced7f58ee006f08d4857faa867b7aaef8e`
- **Merge-Base SHA:** `b8df96720541b9bcab77e233d8143d4b7faa3165`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `b8df96720541b9bcab77e233d8143d4b7faa3165` with the target
  branch)
- **Execution Duration:** `1614.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.20`             | `0.76`            | `4.44`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `22.00`            | `18.70`           | `3.30`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `43.99`            | `44.82`           | `0.83`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `43.99`            | `44.82`           | `0.83`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|5.20 - 0.76| = 4.44$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|22.00 - 18.70| = 3.30$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 62.0 + 0.5 \times 3.5 - 0.3 \times 5.20 - 22.00 + 11.24 = 43.99$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 3.5 - 0.3 \times 0.76 - 18.70 = 44.82$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 3.5 - 0.3 \times 0.76 - 18.70 = 44.82$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.83$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.4` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797685025-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 3.30$). The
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
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
