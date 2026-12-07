# Plan Calibration Report: P-1796644554-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796644507-hac-inline-shallow-wrappers-s9/P-1796644554-ANA-G4N.md`](P-1796644554-ANA-G4N.md)
- **Execution ID:** `E-1796644838-ANA-G4N`
- **Execution Branch:** `I-1796644507-hac-inline-shallow-wrappers-s9/P-1796644554-ANA-G4N/E-1796644838-ANA-G4N/_`
- **Intent Branch:** `I-1796644507-hac-inline-shallow-wrappers-s9/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T12:26:45.000Z`
- **Evaluated Commit SHA:** `fbe244bd71e9a1284b21fdd6b7f5788d9c0bc32f`
- **Base SHA:** `78c8ff3bb55f22ed0bfda8555d971111860165fc`
- **Merge-Base SHA:** `78c8ff3bb55f22ed0bfda8555d971111860165fc`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `122,145`
- **Execution Duration:** `795.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `3.50`             | `0.46`            | `3.04`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.50`             | `5.52`            | `0.98`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `53.34`            | `50.34`           | `3.00`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `53.34`            | `50.34`           | `3.00`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|3.50 - 0.46| = 3.04$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|6.50 - 5.52| = 0.98$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 55.0 + 0.5 \times 2.0 - 0.3 \times 3.50 - 6.50 + 9.84 = 53.34$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 2.0 - 0.3 \times 0.46 - 5.52 = 50.34$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 2.0 - 0.3 \times 0.46 - 5.52 = 50.34$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -3.00$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.4` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796644554-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 0.98$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
