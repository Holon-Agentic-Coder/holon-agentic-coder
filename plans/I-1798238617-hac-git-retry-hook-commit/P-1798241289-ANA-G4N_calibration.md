# Plan Calibration Report: P-1798241289-ANA-G4N

- **Plan Reference:** [`plans/I-1798238617-hac-git-retry-hook-commit/P-1798241289-ANA-G4N.md`](P-1798241289-ANA-G4N.md)
- **Execution ID:** `E-1798241666-ANA-G4N`
- **Execution Branch:** `I-1798238617-hac-git-retry-hook-commit/P-1798241289-ANA-G4N/E-1798241666-ANA-G4N/_`
- **Intent Branch:** `I-1798238617-hac-git-retry-hook-commit/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T06:50:20.000Z`
- **Evaluated Commit SHA:** `9d252a02a545fcc638c60916e75fec23bda56e3b`
- **Base SHA:** `236ff311b9c558a2ae9b2c99573f51594fb6ee90`
- **Merge-Base SHA:** `236ff311b9c558a2ae9b2c99573f51594fb6ee90`
- **Merged Commits:** `5`
- **Patch Size Base:** `target_merge_base` (merge-base `236ff311b9c558a2ae9b2c99573f51594fb6ee90` with the target
  branch)
- **Actual Tokens:** `290,706`
- **Execution Duration:** `880.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.90`             | `3.04`            | `2.86`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `46.00`            | `46.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `57.23`            | `39.44`           | `17.79`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `57.23`            | `39.44`           | `17.79`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|5.90 - 3.04| = 2.86$
- **Impact Error:** $|46.00 - 46.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 46.0 + 0.5 \times 4.0 - 0.3 \times 5.90 - 9.00 + 27.36 = 57.23$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 46.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 7.65 = 39.44$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 46.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 7.65 = 39.44$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -17.79$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (22 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798241289-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 1.35$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `4` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 27 changed file(s).

- Changed files checked: 27
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
