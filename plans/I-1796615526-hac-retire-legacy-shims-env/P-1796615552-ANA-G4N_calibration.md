# Plan Calibration Report: P-1796615552-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796615526-hac-retire-legacy-shims-env/P-1796615552-ANA-G4N.md`](P-1796615552-ANA-G4N.md)
- **Execution ID:** `E-1796616059-ANA-G4N`
- **Execution Branch:** `I-1796615526-hac-retire-legacy-shims-env/P-1796615552-ANA-G4N/E-1796616059-ANA-G4N/_`
- **Intent Branch:** `I-1796615526-hac-retire-legacy-shims-env/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T04:50:47.000Z`
- **Evaluated Commit SHA:** `14273907b412929a82387228667bd7cb0c632b81`
- **Base SHA:** `5e568b9548a2d7b4433594e863119b85c2bd044a`
- **Merge-Base SHA:** `5e568b9548a2d7b4433594e863119b85c2bd044a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.89`             | `1.00`            | `0.11`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `2.86`             | `0.32`            | `2.54`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `55.46`            | `51.30`           | `4.16`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `55.46`            | `51.30`           | `4.16`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.89 - 1.00| = 0.11$
- **Entropy Error:** $|2.86 - 0.32| = 2.54$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.89 \times 55.0 + 0.5 \times 3.0 - 0.3 \times 2.86 - 6.00 + 11.87 = 55.46$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 3.0 - 0.3 \times 0.32 - 5.10 = 51.30$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 3.0 - 0.3 \times 0.32 - 5.10 = 51.30$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.16$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796615552-ANA-G4N` executed with minimal error ($p\_success\_error = 0.11$, $cost\_error = 0.90$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
