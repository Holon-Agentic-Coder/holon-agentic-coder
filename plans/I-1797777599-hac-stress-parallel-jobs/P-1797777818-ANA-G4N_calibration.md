# Plan Calibration Report: P-1797777818-ANA-G4N

- **Plan Reference:** [`plans/I-1797777599-hac-stress-parallel-jobs/P-1797777818-ANA-G4N.md`](P-1797777818-ANA-G4N.md)
- **Execution ID:** `E-1797778087-ANA-G4N`
- **Execution Branch:** `I-1797777599-hac-stress-parallel-jobs/P-1797777818-ANA-G4N/E-1797778087-ANA-G4N/_`
- **Intent Branch:** `I-1797777599-hac-stress-parallel-jobs/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T15:26:30.000Z`
- **Evaluated Commit SHA:** `558567087d631558f36bfda629f7f1bdcc26f4e5`
- **Base SHA:** `c14c41e849585af41de2e4e0acaf4191de964b3d`
- **Merge-Base SHA:** `c14c41e849585af41de2e4e0acaf4191de964b3d`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `447,509`
- **Execution Duration:** `1735.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.71`             | `0.83`            | `2.88`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `70.00`            | `70.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `54.99`            | `58.00`           | `3.01`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `54.99`            | `58.00`           | `3.01`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|3.71 - 0.83| = 2.88$
- **Impact Error:** $|70.00 - 70.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 3.71 - 15.00 + 10.60 = 54.99$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 0.83 - 12.75 = 58.00$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 0.83 - 12.75 = 58.00$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +3.01$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.6` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797777818-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.25$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
