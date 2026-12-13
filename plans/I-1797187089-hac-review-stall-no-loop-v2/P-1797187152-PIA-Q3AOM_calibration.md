# Plan Calibration Report: P-1797187152-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797187089-hac-review-stall-no-loop-v2/P-1797187152-PIA-Q3AOM.md`](P-1797187152-PIA-Q3AOM.md)
- **Execution ID:** `E-1797187940-PIA-Q3AOM`
- **Execution Branch:** `I-1797187089-hac-review-stall-no-loop-v2/P-1797187152-PIA-Q3AOM/E-1797187940-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797187089-hac-review-stall-no-loop-v2/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-13T19:57:14.000Z`
- **Evaluated Commit SHA:** `f0297581f80b48b8507cd9931bb59faa2ae04be0`
- **Base SHA:** `7da90a081bd7ae7e7639742b60dc07ecc7cd760d`
- **Merge-Base SHA:** `7da90a081bd7ae7e7639742b60dc07ecc7cd760d`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `2854.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.75`             | `1.00`            | `0.25`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `12.00`            | `0.99`            | `11.01`                               | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.00`            | `11.05`           | `1.95`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `45.52`            | `51.15`           | `5.63`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `45.52`            | `51.15`           | `5.63`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.75 - 1.00| = 0.25$
- **Entropy Error:** $|12.00 - 0.99| = 11.01$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|13.00 - 11.05| = 1.95$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.75 \times 60.0 + 0.5 \times 5.0 - 0.3 \times 12.00 - 13.00 + 14.62 = 45.52$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 5.0 - 0.3 \times 0.99 - 11.05 = 51.15$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 5.0 - 0.3 \times 0.99 - 11.05 = 51.15$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.63$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.2` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797187152-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.25$, $cost\_error = 1.95$). The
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
- **Review iterations:** `1` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
