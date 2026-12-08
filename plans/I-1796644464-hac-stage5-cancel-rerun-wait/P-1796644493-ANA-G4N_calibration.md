# Plan Calibration Report: P-1796644493-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796644464-hac-stage5-cancel-rerun-wait/P-1796644493-ANA-G4N.md`](P-1796644493-ANA-G4N.md)
- **Execution ID:** `E-1796644801-ANA-G4N`
- **Execution Branch:** `I-1796644464-hac-stage5-cancel-rerun-wait/P-1796644493-ANA-G4N/E-1796644801-ANA-G4N/_`
- **Intent Branch:** `I-1796644464-hac-stage5-cancel-rerun-wait/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T16:40:51.000Z`
- **Evaluated Commit SHA:** `9d98c6a13c3d289ab2047a248d20f3fadaf390bd`
- **Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merge-Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87` with the target
  branch)
- **Actual Tokens:** `125,028`
- **Execution Duration:** `861.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.70`             | `0.62`            | `3.08`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `62.34`            | `69.91`           | `7.57`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `62.34`            | `69.91`           | `7.57`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|3.70 - 0.62| = 3.08$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 3.70 - 14.00 + 9.84 = 62.34$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 0.62 - 11.90 = 69.91$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 0.62 - 11.90 = 69.91$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.57$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.9` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796644493-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 2.10$). The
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

- **Full reviews:** `5`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `4`
- **Pipeline reruns:** `3`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `3`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
