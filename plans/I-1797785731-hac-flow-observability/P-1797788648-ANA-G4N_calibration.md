# Plan Calibration Report: P-1797788648-ANA-G4N

- **Plan Reference:** [`plans/I-1797785731-hac-flow-observability/P-1797788648-ANA-G4N.md`](P-1797788648-ANA-G4N.md)
- **Execution ID:** `E-1797789055-ANA-G4N`
- **Execution Branch:** `I-1797785731-hac-flow-observability/P-1797788648-ANA-G4N/E-1797789055-ANA-G4N/_`
- **Intent Branch:** `I-1797785731-hac-flow-observability/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T22:21:39.000Z`
- **Evaluated Commit SHA:** `a22821d53513f5261930558dffc46f8a7e7e8697`
- **Base SHA:** `42ba7c3073de154f6f9a395ee2b88cb75ffb3d04`
- **Merge-Base SHA:** `42ba7c3073de154f6f9a395ee2b88cb75ffb3d04`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `42ba7c3073de154f6f9a395ee2b88cb75ffb3d04` with the target
  branch)
- **Actual Tokens:** `518,550`
- **Execution Duration:** `2344.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.83`             | `1.00`            | `0.17`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.40`             | `1.87`            | `6.53`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `64.39`            | `71.79`           | `7.40`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `64.39`            | `71.79`           | `7.40`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.83 - 1.00| = 0.17$
- **Entropy Error:** $|8.40 - 1.87| = 6.53$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.83 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 8.40 - 14.00 + 10.60 = 64.39$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 1.87 - 11.90 = 71.79$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 1.87 - 11.90 = 71.79$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.40$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.1` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797788648-ANA-G4N` executed with minimal error ($p\_success\_error = 0.17$, $cost\_error = 2.10$). The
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
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
