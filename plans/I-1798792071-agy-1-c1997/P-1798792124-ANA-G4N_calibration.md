# Plan Calibration Report: P-1798792124-ANA-G4N

- **Plan Reference:** [`plans/I-1798792071-agy-1-c1997/P-1798792124-ANA-G4N.md`](P-1798792124-ANA-G4N.md)
- **Execution ID:** `E-1798792309-ANA-G4N`
- **Execution Branch:** `I-1798792071-agy-1-c1997/P-1798792124-ANA-G4N/E-1798792309-ANA-G4N/_`
- **Intent Branch:** `I-1798792071-agy-1-c1997/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T09:33:54.000Z`
- **Evaluated Commit SHA:** `edbb37a35eb8455f6e0c84505832baf4cd594f9e`
- **Base SHA:** `f6851e53953431c878680eae16648a423200efe7`
- **Merge-Base SHA:** `f6851e53953431c878680eae16648a423200efe7`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `172,123`
- **Execution Duration:** `1094.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.80`             | `1.81`            | `5.99`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `26.50`            | `22.52`           | `3.98`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `61.08`            | `63.69`           | `2.61`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `61.08`            | `63.69`           | `2.61`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|7.80 - 1.81| = 5.99$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|26.50 - 22.52| = 3.98$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 7.80 - 26.50 + 21.87 = 61.08$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 1.81 - 22.52 = 63.69$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 1.81 - 22.52 = 63.69$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.61$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.9` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798792124-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 3.98$). The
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
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 13 changed file(s).

- Changed files checked: 13
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
