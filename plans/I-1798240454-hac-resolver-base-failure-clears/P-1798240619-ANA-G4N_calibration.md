# Plan Calibration Report: P-1798240619-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798240454-hac-resolver-base-failure-clears/P-1798240619-ANA-G4N.md`](P-1798240619-ANA-G4N.md)
- **Execution ID:** `E-1798240891-ANA-G4N`
- **Execution Branch:** `I-1798240454-hac-resolver-base-failure-clears/P-1798240619-ANA-G4N/E-1798240891-ANA-G4N/_`
- **Intent Branch:** `I-1798240454-hac-resolver-base-failure-clears/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T14:37:34.000Z`
- **Evaluated Commit SHA:** `73591ebc9ad208eeeb48187be496c3ad263d9ad2`
- **Base SHA:** `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf`
- **Merge-Base SHA:** `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf`
- **Merged Commits:** `12`
- **Patch Size Base:** `target_merge_base` (merge-base `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf` with the target
  branch)
- **Actual Tokens:** `358,015`
- **Execution Duration:** `1866.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.50`            | `3.04`            | `8.46`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `97.00`            | `97.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `46.00`            | `39.10`           | `6.90`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `6.50`             | `6.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `63.12`            | `60.24`           | `2.88`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `63.12`            | `60.24`           | `2.88`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|11.50 - 3.04| = 8.46$
- **Impact Error:** $|97.00 - 97.00| = 0.00$
- **Cost Error:** $|46.00 - 39.10| = 6.90$
- **Learning Value Error:** $|6.50 - 6.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 97.0 + 0.5 \times 6.5 - 0.3 \times 11.50 - 46.00 + 26.87 = 63.12$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 97.0 + 0.5 \times 6.5 - 0.3 \times 3.04 - 39.10 = 60.24$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 97.0 + 0.5 \times 6.5 - 0.3 \times 3.04 - 39.10 = 60.24$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.88$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (23 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798240619-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 6.90$). The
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

- **Full reviews:** `13`
- **Scoped reviews:** `3`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `7`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `4`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `11` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 37 changed file(s).

- Changed files checked: 37
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
