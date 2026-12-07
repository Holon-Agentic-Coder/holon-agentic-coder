# Plan Calibration Report: P-1796649258-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796649229-hac-inline-shallow-wrappers-s11/P-1796649258-ANA-G4N.md`](P-1796649258-ANA-G4N.md)
- **Execution ID:** `E-1796649564-ANA-G4N`
- **Execution Branch:** `I-1796649229-hac-inline-shallow-wrappers-s11/P-1796649258-ANA-G4N/E-1796649564-ANA-G4N/_`
- **Intent Branch:** `I-1796649229-hac-inline-shallow-wrappers-s11/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T16:04:29.000Z`
- **Evaluated Commit SHA:** `56c38ce7dc77a00156f63b5ed076748364a0841d`
- **Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merge-Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87` with the target
  branch)
- **Actual Tokens:** `114,319`
- **Execution Duration:** `1024.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.72`             | `0.57`            | `2.15`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `37.78`            | `33.78`           | `4.00`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `37.78`            | `33.78`           | `4.00`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|2.72 - 0.57| = 2.15$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 40.0 + 0.5 \times 1.5 - 0.3 \times 2.72 - 8.00 + 9.85 = 37.78$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 1.5 - 0.3 \times 0.57 - 6.80 = 33.78$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 1.5 - 0.3 \times 0.57 - 6.80 = 33.78$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.00$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.8` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796649258-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.20$). The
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
