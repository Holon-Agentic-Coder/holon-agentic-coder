# Plan Calibration Report: P-1798240619-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798240454-hac-resolver-base-failure-clears/P-1798240619-ANA-G4N.md`](P-1798240619-ANA-G4N.md)
- **Execution ID:** `E-1798240891-ANA-G4N`
- **Execution Branch:** `I-1798240454-hac-resolver-base-failure-clears/P-1798240619-ANA-G4N/E-1798240891-ANA-G4N/_`
- **Intent Branch:** `I-1798240454-hac-resolver-base-failure-clears/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T06:22:45.000Z`
- **Evaluated Commit SHA:** `b7ebd4653b8623b4e326e2ce603e56e4dd20c839`
- **Base SHA:** `236ff311b9c558a2ae9b2c99573f51594fb6ee90`
- **Merge-Base SHA:** `236ff311b9c558a2ae9b2c99573f51594fb6ee90`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `236ff311b9c558a2ae9b2c99573f51594fb6ee90` with the target
  branch)
- **Actual Tokens:** `489,489`
- **Execution Duration:** `4499.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `12.40`            | `3.04`            | `9.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `92.00`            | `92.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `21.50`            | `18.27`           | `3.23`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `6.50`             | `6.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `82.67`            | `76.07`           | `6.60`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `82.67`            | `76.07`           | `6.60`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|12.40 - 3.04| = 9.36$
- **Impact Error:** $|92.00 - 92.00| = 0.00$
- **Cost Error:** $|21.50 - 18.27| = 3.23$
- **Learning Value Error:** $|6.50 - 6.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 92.0 + 0.5 \times 6.5 - 0.3 \times 12.40 - 21.50 + 27.36 = 82.67$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 92.0 + 0.5 \times 6.5 - 0.3 \times 3.04 - 18.27 = 76.07$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 92.0 + 0.5 \times 6.5 - 0.3 \times 3.04 - 18.27 = 76.07$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.60$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (20 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798240619-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 3.23$). The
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

- **Full reviews:** `4`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 26 changed file(s).

- Changed files checked: 26
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
