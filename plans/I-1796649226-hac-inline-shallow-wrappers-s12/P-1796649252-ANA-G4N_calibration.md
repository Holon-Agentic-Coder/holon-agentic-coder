# Plan Calibration Report: P-1796649252-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796649226-hac-inline-shallow-wrappers-s12/P-1796649252-ANA-G4N.md`](P-1796649252-ANA-G4N.md)
- **Execution ID:** `E-1796649514-ANA-G4N`
- **Execution Branch:** `I-1796649226-hac-inline-shallow-wrappers-s12/P-1796649252-ANA-G4N/E-1796649514-ANA-G4N/_`
- **Intent Branch:** `I-1796649226-hac-inline-shallow-wrappers-s12/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T15:08:53.000Z`
- **Evaluated Commit SHA:** `80105e9766de0bdb86985195077b1c1424cae715`
- **Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merge-Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87` with the target
  branch)
- **Actual Tokens:** `99,306`
- **Execution Duration:** `827.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `2.15`             | `0.49`            | `1.66`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `22.00`            | `22.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `4.80`             | `4.08`            | `0.72`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `25.17`            | `18.52`           | `6.65`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `25.17`            | `18.52`           | `6.65`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|2.15 - 0.49| = 1.66$
- **Impact Error:** $|22.00 - 22.00| = 0.00$
- **Cost Error:** $|4.80 - 4.08| = 0.72$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 22.0 + 0.5 \times 1.5 - 0.3 \times 2.15 - 4.80 + 9.85 = 25.17$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 22.0 + 0.5 \times 1.5 - 0.3 \times 0.49 - 4.08 = 18.52$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 22.0 + 0.5 \times 1.5 - 0.3 \times 0.49 - 4.08 = 18.52$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.65$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.5` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796649252-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 0.72$). The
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

- **Full reviews:** `3`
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
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
