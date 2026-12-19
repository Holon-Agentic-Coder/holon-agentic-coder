# Plan Calibration Report: P-1797691335-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797690926-hac-stage3-local-branch-resume/P-1797691335-ANA-G4N.md`](P-1797691335-ANA-G4N.md)
- **Execution ID:** `E-1797691561-ANA-G4N`
- **Execution Branch:** `I-1797690926-hac-stage3-local-branch-resume/P-1797691335-ANA-G4N/E-1797691561-ANA-G4N/_`
- **Intent Branch:** `I-1797690926-hac-stage3-local-branch-resume/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-19T15:26:29.000Z`
- **Evaluated Commit SHA:** `607c851246bd677990aa73a8c3eec2d22058db40`
- **Base SHA:** `98b383d5227249ccc090d8b73856dc95e0b69326`
- **Merge-Base SHA:** `98b383d5227249ccc090d8b73856dc95e0b69326`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `123,395`
- **Execution Duration:** `1853.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.33`             | `0.16`            | `1.17`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.50`             | `5.52`            | `0.98`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `51.65`            | `50.43`           | `1.22`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `51.65`            | `50.43`           | `1.22`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|1.33 - 0.16| = 1.17$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|6.50 - 5.52| = 0.98$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 55.0 + 0.5 \times 2.0 - 0.3 \times 1.33 - 6.50 + 10.80 = 51.65$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 2.0 - 0.3 \times 0.16 - 5.52 = 50.43$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 2.0 - 0.3 \times 0.16 - 5.52 = 50.43$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.22$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.4` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797691335-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 0.98$). The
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
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
