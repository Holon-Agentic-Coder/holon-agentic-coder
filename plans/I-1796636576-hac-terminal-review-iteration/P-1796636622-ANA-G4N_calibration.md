# Plan Calibration Report: P-1796636622-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796636576-hac-terminal-review-iteration/P-1796636622-ANA-G4N.md`](P-1796636622-ANA-G4N.md)
- **Execution ID:** `E-1796639003-ANA-G4N`
- **Execution Branch:** `I-1796636576-hac-terminal-review-iteration/P-1796636622-ANA-G4N/E-1796639003-ANA-G4N/_`
- **Intent Branch:** `I-1796636576-hac-terminal-review-iteration/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T11:03:06.000Z`
- **Evaluated Commit SHA:** `c1bdbb95148d4d7c475cc77f5b119076f0746678`
- **Base SHA:** `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b`
- **Merge-Base SHA:** `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b` with the target
  branch)
- **Actual Tokens:** `245,644`
- **Execution Duration:** `1460.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.50`             | `1.48`            | `4.02`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `65.00`            | `65.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `11.00`            | `9.35`            | `1.65`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `55.02`            | `57.71`           | `2.69`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `55.02`            | `57.71`           | `2.69`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|5.50 - 1.48| = 4.02$
- **Impact Error:** $|65.00 - 65.00| = 0.00$
- **Cost Error:** $|11.00 - 9.35| = 1.65$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 65.0 + 0.5 \times 5.0 - 0.3 \times 5.50 - 11.00 + 11.87 = 55.02$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 65.0 + 0.5 \times 5.0 - 0.3 \times 1.48 - 9.35 = 57.71$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 65.0 + 0.5 \times 5.0 - 0.3 \times 1.48 - 9.35 = 57.71$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.69$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.8` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796636622-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 1.65$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
