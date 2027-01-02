# Plan Calibration Report: P-1798862978-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798857461-hac-verify-promote-in-review/P-1798862978-ANA-G4N.md`](P-1798862978-ANA-G4N.md)
- **Execution ID:** `E-1798863152-ANA-G4N`
- **Execution Branch:** `I-1798857461-hac-verify-promote-in-review/P-1798862978-ANA-G4N/E-1798863152-ANA-G4N/_`
- **Intent Branch:** `I-1798857461-hac-verify-promote-in-review/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-02T06:27:37.000Z`
- **Evaluated Commit SHA:** `c36ac7218499499c20e88dc5a1f7afb3ceb97b25`
- **Base SHA:** `6f77d1aada9cac73e6a4896d37ba52d3db5b3f39`
- **Merge-Base SHA:** `6f77d1aada9cac73e6a4896d37ba52d3db5b3f39`
- **Merged Commits:** `6`
- **Patch Size Base:** `target_merge_base` (merge-base `6f77d1aada9cac73e6a4896d37ba52d3db5b3f39` with the target
  branch)
- **Actual Tokens:** `81,798`
- **Execution Duration:** `885.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.94`             | `1.00`            | `0.06`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.30`             | `2.01`            | `0.71`                                | High (≤ 1.0)    | Underestimated Risk     |
| **Impact**                                         | `16.00`            | `16.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `3.00`             | `2.55`            | `0.45`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `0.60`             | `0.60`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `36.43`            | `13.15`           | `23.28`                               | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `36.43`            | `13.15`           | `23.28`                               | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.94 - 1.00| = 0.06$
- **Entropy Error:** $|1.30 - 2.01| = 0.71$
- **Impact Error:** $|16.00 - 16.00| = 0.00$
- **Cost Error:** $|3.00 - 2.55| = 0.45$
- **Learning Value Error:** $|0.60 - 0.60| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.94 \times 16.0 + 0.5 \times 0.6 - 0.3 \times 1.30 - 3.00 + 24.48 = 36.43$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 16.0 + 0.5 \times 0.6 - 0.3 \times 2.01 - 2.55 = 13.15$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 16.0 + 0.5 \times 0.6 - 0.3 \times 2.01 - 2.55 = 13.15$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -23.28$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.6` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798862978-ANA-G4N` executed with minimal error ($p\_success\_error = 0.06$, $cost\_error = 0.45$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 15 changed file(s).

- Changed files checked: 15
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
