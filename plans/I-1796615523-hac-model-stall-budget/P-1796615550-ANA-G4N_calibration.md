# Plan Calibration Report: P-1796615550-ANA-G4N

- **Plan Reference:** [`plans/I-1796615523-hac-model-stall-budget/P-1796615550-ANA-G4N.md`](P-1796615550-ANA-G4N.md)
- **Execution ID:** `E-1796616221-ANA-G4N`
- **Execution Branch:** `I-1796615523-hac-model-stall-budget/P-1796615550-ANA-G4N/E-1796616221-ANA-G4N/_`
- **Intent Branch:** `I-1796615523-hac-model-stall-budget/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T05:01:15.000Z`
- **Evaluated Commit SHA:** `65a3ba68212cfffc75c86173f31e5f90a3418f47`
- **Base SHA:** `66a693564b15b2865cdd4ba1ce05319c4e2bfc45`
- **Merge-Base SHA:** `66a693564b15b2865cdd4ba1ce05319c4e2bfc45`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.70`             | `1.69`            | `5.01`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `94.00`            | `94.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `11.00`            | `9.35`            | `1.65`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `6.00`             | `6.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `82.70`            | `87.14`           | `4.44`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `82.70`            | `87.14`           | `4.44`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|6.70 - 1.69| = 5.01$
- **Impact Error:** $|94.00 - 94.00| = 0.00$
- **Cost Error:** $|11.00 - 9.35| = 1.65$
- **Learning Value Error:** $|6.00 - 6.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 94.0 + 0.5 \times 6.0 - 0.3 \times 6.70 - 11.00 + 11.87 = 82.70$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 94.0 + 0.5 \times 6.0 - 0.3 \times 1.69 - 9.35 = 87.14$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 94.0 + 0.5 \times 6.0 - 0.3 \times 1.69 - 9.35 = 87.14$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +4.44$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.5` (13 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796615550-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.65$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 18 changed file(s).

- Changed files checked: 18
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
