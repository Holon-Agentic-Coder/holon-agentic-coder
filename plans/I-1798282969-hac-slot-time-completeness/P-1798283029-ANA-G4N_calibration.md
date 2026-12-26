# Plan Calibration Report: P-1798283029-ANA-G4N

- **Plan Reference:** [`plans/I-1798282969-hac-slot-time-completeness/P-1798283029-ANA-G4N.md`](P-1798283029-ANA-G4N.md)
- **Execution ID:** `E-1798283326-ANA-G4N`
- **Execution Branch:** `I-1798282969-hac-slot-time-completeness/P-1798283029-ANA-G4N/E-1798283326-ANA-G4N/_`
- **Intent Branch:** `I-1798282969-hac-slot-time-completeness/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T12:27:27.000Z`
- **Evaluated Commit SHA:** `8dd04c11f06d444d6af7b3bee29bdc4c1c4e7bd7`
- **Base SHA:** `6babe5627e25c0d05d2f8c264d72b6f811c0c3e0`
- **Merge-Base SHA:** `6babe5627e25c0d05d2f8c264d72b6f811c0c3e0`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `277,663`
- **Execution Duration:** `1081.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.50`             | `2.57`            | `5.93`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `62.99`            | `60.33`           | `2.66`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `62.99`            | `60.33`           | `2.66`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|8.50 - 2.57| = 5.93$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 80.0 + 0.5 \times 3.0 - 0.3 \times 8.50 - 24.00 + 25.64 = 62.99$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 3.0 - 0.3 \times 2.57 - 20.40 = 60.33$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 3.0 - 0.3 \times 2.57 - 20.40 = 60.33$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.66$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `8.4` (13 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798283029-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 3.60$). The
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
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 18 changed file(s).

- Changed files checked: 18
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
