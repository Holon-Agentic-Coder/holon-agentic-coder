# Plan Calibration Report: P-1798289431-ANA-G4N

- **Plan Reference:** [`plans/I-1798289380-hac-event-hub-socket-check/P-1798289431-ANA-G4N.md`](P-1798289431-ANA-G4N.md)
- **Execution ID:** `E-1798289654-ANA-G4N`
- **Execution Branch:** `I-1798289380-hac-event-hub-socket-check/P-1798289431-ANA-G4N/E-1798289654-ANA-G4N/_`
- **Intent Branch:** `I-1798289380-hac-event-hub-socket-check/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T13:20:06.000Z`
- **Evaluated Commit SHA:** `f00da4c17cfab89809a73a2d05ed5e75a18fbc21`
- **Base SHA:** `38ddf170a1f6f1b7484a955ccb44396d65aa4ce3`
- **Merge-Base SHA:** `38ddf170a1f6f1b7484a955ccb44396d65aa4ce3`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `107,199`
- **Execution Duration:** `277.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.79`             | `1.00`            | `0.21`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.04`             | `0.59`            | `2.45`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `22.00`            | `18.70`           | `3.30`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `75.33`            | `72.62`           | `2.71`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `75.33`            | `72.62`           | `2.71`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.79 - 1.00| = 0.21$
- **Entropy Error:** $|3.04 - 0.59| = 2.45$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|22.00 - 18.70| = 3.30$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.79 \times 90.0 + 0.5 \times 3.0 - 0.3 \times 3.04 - 22.00 + 25.64 = 75.33$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 3.0 - 0.3 \times 0.59 - 18.70 = 72.62$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 3.0 - 0.3 \times 0.59 - 18.70 = 72.62$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.71$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.8` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798289431-ANA-G4N` executed with minimal error ($p\_success\_error = 0.21$, $cost\_error = 3.30$). The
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
