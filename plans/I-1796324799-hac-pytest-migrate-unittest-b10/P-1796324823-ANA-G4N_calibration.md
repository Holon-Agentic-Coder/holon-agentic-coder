# Plan Calibration Report: P-1796324823-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796324799-hac-pytest-migrate-unittest-b10/P-1796324823-ANA-G4N.md`](P-1796324823-ANA-G4N.md)
- **Execution ID:** `E-1796325205-ANA-G4N`
- **Execution Branch:** `I-1796324799-hac-pytest-migrate-unittest-b10/P-1796324823-ANA-G4N/E-1796325205-ANA-G4N/_`
- **Intent Branch:** `I-1796324799-hac-pytest-migrate-unittest-b10/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T20:25:45.000Z`
- **Evaluated Commit SHA:** `017d611076de8d734a7b77c09ddf4d2aeb5ba3dd`
- **Base SHA:** `280a94d8fb4277526dc8a322f46a7a55ecc9fdc6`
- **Merge-Base SHA:** `280a94d8fb4277526dc8a322f46a7a55ecc9fdc6`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.80`             | `2.27`            | `3.53`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.50`            | `8.92`            | `1.58`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `56.76`            | `66.90`           | `10.14`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `56.76`            | `66.90`           | `10.14`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|5.80 - 2.27| = 3.53$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|10.50 - 8.92| = 1.58$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 75.0 + 0.5 \times 3.0 - 0.3 \times 5.80 - 10.50 = 56.76$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 3.0 - 0.3 \times 2.27 - 8.92 = 66.90$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 3.0 - 0.3 \times 2.27 - 8.92 = 66.90$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +10.14$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `7.5` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796324823-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.58$). The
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
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 15 changed file(s).

- Changed files checked: 15
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
