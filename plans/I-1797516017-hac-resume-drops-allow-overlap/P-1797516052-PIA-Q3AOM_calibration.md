# Plan Calibration Report: P-1797516052-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797516017-hac-resume-drops-allow-overlap/P-1797516052-PIA-Q3AOM.md`](P-1797516052-PIA-Q3AOM.md)
- **Execution ID:** `E-1797516493-PIA-Q3AOM`
- **Execution Branch:** `I-1797516017-hac-resume-drops-allow-overlap/P-1797516052-PIA-Q3AOM/E-1797516493-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797516017-hac-resume-drops-allow-overlap/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T14:35:47.000Z`
- **Evaluated Commit SHA:** `7d904526f15666e6d9832e5b13489c0db0e121c8`
- **Base SHA:** `6c47b5239721643f5d912ec39f34b9ddcd4c4d87`
- **Merge-Base SHA:** `6c47b5239721643f5d912ec39f34b9ddcd4c4d87`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1174.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `4.60`             | `0.31`            | `4.29`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `9.50`             | `9.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `4.00`             | `3.40`            | `0.60`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `13.14`            | `7.51`            | `5.63`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `13.14`            | `7.51`            | `5.63`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|4.60 - 0.31| = 4.29$
- **Impact Error:** $|9.50 - 9.50| = 0.00$
- **Cost Error:** $|4.00 - 3.40| = 0.60$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 9.5 + 0.5 \times 3.0 - 0.3 \times 4.60 - 4.00 + 8.28 = 13.14$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 9.5 + 0.5 \times 3.0 - 0.3 \times 0.31 - 3.40 = 7.51$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 9.5 + 0.5 \times 3.0 - 0.3 \times 0.31 - 3.40 = 7.51$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.63$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797516052-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 0.60$). The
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
