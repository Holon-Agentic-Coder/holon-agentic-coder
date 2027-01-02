# Plan Calibration Report: P-1798861130-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1798270949-hac-amend-interrupted-resume/P-1798271319-CLA-CF5.2/P-1798861130-ANA-G4N-2.md`](P-1798861130-ANA-G4N-2.md)
- **Execution ID:** `E-1798867891-ANA-G4N`
- **Execution Branch:**
  `I-1798270949-hac-amend-interrupted-resume/P-1798271319-CLA-CF5.2/P-1798861130-ANA-G4N-2/E-1798867891-ANA-G4N/_`
- **Intent Branch:** `I-1798270949-hac-amend-interrupted-resume/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-02T06:35:27.000Z`
- **Evaluated Commit SHA:** `bc9e20b91905c8809902b4ce92a1252ee9824f43`
- **Base SHA:** `652bc8c5df349e2aaedb5f8f0e160172aa57e40b`
- **Merge-Base SHA:** `652bc8c5df349e2aaedb5f8f0e160172aa57e40b`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `300,031`
- **Execution Duration:** `1704.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.80`             | `1.99`            | `5.81`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `70.09`            | `66.25`           | `3.84`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `70.09`            | `66.25`           | `3.84`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|7.80 - 1.99| = 5.81$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 7.80 - 24.00 + 24.48 = 70.09$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 1.99 - 20.40 = 66.25$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 1.99 - 20.40 = 66.25$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -3.84$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.5` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798861130-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 3.60$). The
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
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 29 changed file(s).

- Changed files checked: 29
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
