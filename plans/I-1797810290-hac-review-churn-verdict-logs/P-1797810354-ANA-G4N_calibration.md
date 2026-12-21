# Plan Calibration Report: P-1797810354-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797810290-hac-review-churn-verdict-logs/P-1797810354-ANA-G4N.md`](P-1797810354-ANA-G4N.md)
- **Execution ID:** `E-1797810534-ANA-G4N`
- **Execution Branch:** `I-1797810290-hac-review-churn-verdict-logs/P-1797810354-ANA-G4N/E-1797810534-ANA-G4N/_`
- **Intent Branch:** `I-1797810290-hac-review-churn-verdict-logs/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-21T00:11:21.000Z`
- **Evaluated Commit SHA:** `837c40a6d59782227f9a7aa1ad577a6b93b47575`
- **Base SHA:** `dfccd890dcbf1c565d536381a25497fa9e5f1d75`
- **Merge-Base SHA:** `dfccd890dcbf1c565d536381a25497fa9e5f1d75`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `150,351`
- **Execution Duration:** `908.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.20`             | `0.53`            | `3.67`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `58.00`            | `58.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.50`             | `8.07`            | `1.43`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `54.17`            | `52.02`           | `2.15`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `54.17`            | `52.02`           | `2.15`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|4.20 - 0.53| = 3.67$
- **Impact Error:** $|58.00 - 58.00| = 0.00$
- **Cost Error:** $|9.50 - 8.07| = 1.43$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 58.0 + 0.5 \times 4.5 - 0.3 \times 4.20 - 9.50 + 10.48 = 54.17$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 58.0 + 0.5 \times 4.5 - 0.3 \times 0.53 - 8.07 = 52.02$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 58.0 + 0.5 \times 4.5 - 0.3 \times 0.53 - 8.07 = 52.02$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.15$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797810354-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.43$). The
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
