# Plan Calibration Report: P-1796644490-ANA-G4N

- **Plan Reference:** [`plans/I-1796644460-hac-base-ci-pending-budget/P-1796644490-ANA-G4N.md`](P-1796644490-ANA-G4N.md)
- **Execution ID:** `E-1796644957-ANA-G4N`
- **Execution Branch:** `I-1796644460-hac-base-ci-pending-budget/P-1796644490-ANA-G4N/E-1796644957-ANA-G4N/_`
- **Intent Branch:** `I-1796644460-hac-base-ci-pending-budget/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T13:00:31.000Z`
- **Evaluated Commit SHA:** `3ab4f3409616ba81a0639e07fc60e3772eca94d6`
- **Base SHA:** `cd48c3dbccbc8a07ea8479851a5678493bd1c4ac`
- **Merge-Base SHA:** `cd48c3dbccbc8a07ea8479851a5678493bd1c4ac`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `216,925`
- **Execution Duration:** `963.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.51`             | `0.72`            | `2.79`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.21`            | `61.38`           | `3.17`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `58.21`            | `61.38`           | `3.17`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|3.51 - 0.72| = 2.79$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 72.0 + 0.5 \times 3.0 - 0.3 \times 3.51 - 14.00 + 9.85 = 58.21$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 3.0 - 0.3 \times 0.72 - 11.90 = 61.38$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 3.0 - 0.3 \times 0.72 - 11.90 = 61.38$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +3.17$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.3` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796644490-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.10$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
