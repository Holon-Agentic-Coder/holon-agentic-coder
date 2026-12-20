# Plan Calibration Report: P-1797777674-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797777314-hac-prior-dispositions-context/P-1797777674-ANA-G4N.md`](P-1797777674-ANA-G4N.md)
- **Execution ID:** `E-1797777881-ANA-G4N`
- **Execution Branch:** `I-1797777314-hac-prior-dispositions-context/P-1797777674-ANA-G4N/E-1797777881-ANA-G4N/_`
- **Intent Branch:** `I-1797777314-hac-prior-dispositions-context/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T15:20:17.000Z`
- **Evaluated Commit SHA:** `c849ece0ce0602fd7b59b33b86b69e09c57c3c91`
- **Base SHA:** `c9e3f9503581932238f3d2b29abe34c6337e1fbf`
- **Merge-Base SHA:** `c9e3f9503581932238f3d2b29abe34c6337e1fbf`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `110,000`
- **Execution Duration:** `1427.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.81`             | `0.51`            | `2.30`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `68.00`            | `68.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.00`            | `10.20`           | `1.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `57.24`            | `58.65`           | `1.41`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `57.24`            | `58.65`           | `1.41`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|2.81 - 0.51| = 2.30$
- **Impact Error:** $|68.00 - 68.00| = 0.00$
- **Cost Error:** $|12.00 - 10.20| = 1.80$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 68.0 + 0.5 \times 2.0 - 0.3 \times 2.81 - 12.00 + 10.60 = 57.24$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 68.0 + 0.5 \times 2.0 - 0.3 \times 0.51 - 10.20 = 58.65$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 68.0 + 0.5 \times 2.0 - 0.3 \times 0.51 - 10.20 = 58.65$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.41$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797777674-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.80$). The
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
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
