# Plan Calibration Report: P-1798792249-ANA-G4N

- **Plan Reference:** [`plans/I-1798792197-agy-4-c2065/P-1798792249-ANA-G4N.md`](P-1798792249-ANA-G4N.md)
- **Execution ID:** `E-1798792440-ANA-G4N`
- **Execution Branch:** `I-1798792197-agy-4-c2065/P-1798792249-ANA-G4N/E-1798792440-ANA-G4N/_`
- **Intent Branch:** `I-1798792197-agy-4-c2065/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T09:05:42.000Z`
- **Evaluated Commit SHA:** `3b9dcf0bac42110f39244897d83b71450f05edbf`
- **Base SHA:** `05a9460fa14b5e8f1b69b844533b49051492e347`
- **Merge-Base SHA:** `05a9460fa14b5e8f1b69b844533b49051492e347`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `166,785`
- **Execution Duration:** `788.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.71`             | `1.00`            | `0.29`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.60`             | `0.81`            | `5.79`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `20.00`            | `17.00`           | `3.00`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `66.04`            | `75.01`           | `8.97`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `66.04`            | `75.01`           | `8.97`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.71 - 1.00| = 0.29$
- **Entropy Error:** $|6.60 - 0.81| = 5.79$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|20.00 - 17.00| = 3.00$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.71 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 6.60 - 20.00 + 21.87 = 66.04$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 0.81 - 17.00 = 75.01$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 0.81 - 17.00 = 75.01$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.97$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.6` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798792249-ANA-G4N` executed with minimal error ($p\_success\_error = 0.29$, $cost\_error = 3.00$). The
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
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
