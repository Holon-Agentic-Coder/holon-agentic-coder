# Plan Calibration Report: P-1796649284-ANA-G4N

- **Plan Reference:** [`plans/I-1796649256-hac-scripts-nesting4-s5/P-1796649284-ANA-G4N.md`](P-1796649284-ANA-G4N.md)
- **Execution ID:** `E-1796649589-ANA-G4N`
- **Execution Branch:** `I-1796649256-hac-scripts-nesting4-s5/P-1796649284-ANA-G4N/E-1796649589-ANA-G4N/_`
- **Intent Branch:** `I-1796649256-hac-scripts-nesting4-s5/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T16:01:14.000Z`
- **Evaluated Commit SHA:** `050dac47ddceb24fd1fe0990bc4ecb7ff30916c5`
- **Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merge-Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87` with the target
  branch)
- **Actual Tokens:** `142,099`
- **Execution Duration:** `876.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.69`             | `0.55`            | `2.14`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `70.00`            | `70.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `6.50`             | `5.52`            | `0.98`                                | High (≤ 1.0)    | Highly Accurate            |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `63.04`            | `65.32`           | `2.28`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `63.04`            | `65.32`           | `2.28`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|2.69 - 0.55| = 2.14$
- **Impact Error:** $|70.00 - 70.00| = 0.00$
- **Cost Error:** $|6.50 - 5.52| = 0.98$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 2.69 - 6.50 + 9.84 = 63.04$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 0.55 - 5.52 = 65.32$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 0.55 - 5.52 = 65.32$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.28$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.7` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796649284-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 0.98$). The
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

- **Full reviews:** `2`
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
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
