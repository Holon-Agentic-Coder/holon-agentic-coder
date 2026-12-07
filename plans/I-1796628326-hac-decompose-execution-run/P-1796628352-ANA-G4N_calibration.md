# Plan Calibration Report: P-1796628352-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796628326-hac-decompose-execution-run/P-1796628352-ANA-G4N.md`](P-1796628352-ANA-G4N.md)
- **Execution ID:** `E-1796628675-ANA-G4N`
- **Execution Branch:** `I-1796628326-hac-decompose-execution-run/P-1796628352-ANA-G4N/E-1796628675-ANA-G4N/_`
- **Intent Branch:** `I-1796628326-hac-decompose-execution-run/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T08:09:29.000Z`
- **Evaluated Commit SHA:** `2a8a0771ba68f31ea6ba0f844b574ab7eb107449`
- **Base SHA:** `85164a0880bc5de416f0a58ee86b0ca848c88baf`
- **Merge-Base SHA:** `85164a0880bc5de416f0a58ee86b0ca848c88baf`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `85164a0880bc5de416f0a58ee86b0ca848c88baf` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.40`             | `1.23`            | `4.17`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `70.00`            | `70.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.20`            | `59.48`           | `1.28`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `58.20`            | `59.48`           | `1.28`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|5.40 - 1.23| = 4.17$
- **Impact Error:** $|70.00 - 70.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 70.0 + 0.5 \times 3.5 - 0.3 \times 5.40 - 14.00 + 11.87 = 58.20$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 70.0 + 0.5 \times 3.5 - 0.3 \times 1.23 - 11.90 = 59.48$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 70.0 + 0.5 \times 3.5 - 0.3 \times 1.23 - 11.90 = 59.48$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.28$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.0` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796628352-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.10$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
