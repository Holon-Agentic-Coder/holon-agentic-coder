# Plan Calibration Report: P-1797806047-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797805994-hac-terminal-move-in-review/P-1797806047-ANA-G4N.md`](P-1797806047-ANA-G4N.md)
- **Execution ID:** `E-1797806301-ANA-G4N`
- **Execution Branch:** `I-1797805994-hac-terminal-move-in-review/P-1797806047-ANA-G4N/E-1797806301-ANA-G4N/_`
- **Intent Branch:** `I-1797805994-hac-terminal-move-in-review/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T22:59:33.000Z`
- **Evaluated Commit SHA:** `601a00fc2d0bf18d4ef1f84151e95f15a349ab57`
- **Base SHA:** `c317c113dcfcd7de1be72e965dc6a5fb2621d5ff`
- **Merge-Base SHA:** `fe12a3d37041e16a8d4c9062d000d3a404f3ac67`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `fe12a3d37041e16a8d4c9062d000d3a404f3ac67` with the target
  branch)
- **Actual Tokens:** `299,544`
- **Execution Duration:** `746.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.83`             | `1.00`            | `0.17`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.91`             | `0.89`            | `3.02`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `66.00`            | `73.83`           | `7.83`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `66.00`            | `73.83`           | `7.83`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.83 - 1.00| = 0.17$
- **Entropy Error:** $|3.91 - 0.89| = 3.02$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.83 \times 85.0 + 0.5 \times 2.0 - 0.3 \times 3.91 - 14.00 + 9.63 = 66.00$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 2.0 - 0.3 \times 0.89 - 11.90 = 73.83$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 2.0 - 0.3 \times 0.89 - 11.90 = 73.83$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.83$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.8` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797806047-ANA-G4N` executed with minimal error ($p\_success\_error = 0.17$, $cost\_error = 2.10$). The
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
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
