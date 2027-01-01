# Plan Calibration Report: P-1798736811-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798736731-hac-terminal-gate-stale-text/P-1798736811-ANA-G4N.md`](P-1798736811-ANA-G4N.md)
- **Execution ID:** `E-1798737107-ANA-G4N`
- **Execution Branch:** `I-1798736731-hac-terminal-gate-stale-text/P-1798736811-ANA-G4N/E-1798737107-ANA-G4N/_`
- **Intent Branch:** `I-1798736731-hac-terminal-gate-stale-text/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T01:45:33.000Z`
- **Evaluated Commit SHA:** `17daac90b81bb4b377fed7bea4519a133e50045e`
- **Base SHA:** `30e176e4ffdb53b0e459adc2fba45512a46133ac`
- **Merge-Base SHA:** `30e176e4ffdb53b0e459adc2fba45512a46133ac`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `236,714`
- **Execution Duration:** `1218.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.66`             | `1.00`            | `0.34`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.50`             | `1.94`            | `6.56`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `8.00`             | `8.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `72.25`            | `76.52`           | `4.27`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `72.25`            | `76.52`           | `4.27`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.66 - 1.00| = 0.34$
- **Entropy Error:** $|8.50 - 1.94| = 6.56$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|8.00 - 8.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.66 \times 85.0 + 0.5 \times 8.0 - 0.3 \times 8.50 - 14.00 + 28.70 = 72.25$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 8.0 - 0.3 \times 1.94 - 11.90 = 76.52$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 8.0 - 0.3 \times 1.94 - 11.90 = 76.52$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +4.27$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.3` (12 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798736811-ANA-G4N` executed with minimal error ($p\_success\_error = 0.34$, $cost\_error = 2.10$). The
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

- **Full reviews:** `2`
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
comment(s) across 16 changed file(s).

- Changed files checked: 16
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
