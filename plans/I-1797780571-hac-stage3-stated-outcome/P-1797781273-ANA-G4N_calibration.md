# Plan Calibration Report: P-1797781273-ANA-G4N

- **Plan Reference:** [`plans/I-1797780571-hac-stage3-stated-outcome/P-1797781273-ANA-G4N.md`](P-1797781273-ANA-G4N.md)
- **Execution ID:** `E-1797781483-ANA-G4N`
- **Execution Branch:** `I-1797780571-hac-stage3-stated-outcome/P-1797781273-ANA-G4N/E-1797781483-ANA-G4N/_`
- **Intent Branch:** `I-1797780571-hac-stage3-stated-outcome/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T16:56:15.000Z`
- **Evaluated Commit SHA:** `3e34d4ed24605bdbd7accfa74b290970c6193591`
- **Base SHA:** `b0091e4c6ce5da0395bba270b3feb4fec6451fe2`
- **Merge-Base SHA:** `b0091e4c6ce5da0395bba270b3feb4fec6451fe2`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `500,347`
- **Execution Duration:** `2648.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.60`             | `1.23`            | `2.37`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.20`             | `3.20`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `40.12`            | `39.33`           | `0.79`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `40.12`            | `39.33`           | `0.79`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|3.60 - 1.23| = 2.37$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.20 - 3.20| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 50.0 + 0.5 \times 3.2 - 0.3 \times 3.60 - 14.00 + 10.60 = 40.12$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 3.2 - 0.3 \times 1.23 - 11.90 = 39.33$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 3.2 - 0.3 \times 1.23 - 11.90 = 39.33$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.79$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.0` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797781273-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.10$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
