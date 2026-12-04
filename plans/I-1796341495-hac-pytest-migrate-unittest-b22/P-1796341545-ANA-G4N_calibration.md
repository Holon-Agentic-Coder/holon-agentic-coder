# Plan Calibration Report: P-1796341545-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796341495-hac-pytest-migrate-unittest-b22/P-1796341545-ANA-G4N.md`](P-1796341545-ANA-G4N.md)
- **Execution ID:** `E-1796341757-ANA-G4N`
- **Execution Branch:** `I-1796341495-hac-pytest-migrate-unittest-b22/P-1796341545-ANA-G4N/E-1796341757-ANA-G4N/_`
- **Intent Branch:** `I-1796341495-hac-pytest-migrate-unittest-b22/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-04T00:34:43.000Z`
- **Evaluated Commit SHA:** `a5469f8e0cbb79241b14a6fa0386befa183bf5f3`
- **Base SHA:** `a3b5b48e48dab1122cb11d9dcc53342c0c4bc912`
- **Merge-Base SHA:** `a3b5b48e48dab1122cb11d9dcc53342c0c4bc912`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.40`             | `0.59`            | `4.81`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.00`            | `11.05`           | `1.95`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `41.13`            | `50.52`           | `9.39`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `41.13`            | `50.52`           | `9.39`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|5.40 - 0.59| = 4.81$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|13.00 - 11.05| = 1.95$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 5.40 - 13.00 = 41.13$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 0.59 - 11.05 = 50.52$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 0.59 - 11.05 = 50.52$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.39$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.8` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796341545-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.95$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 1 docstring(s) and removed 1
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 1
- Removed comments (not '# why:'): 1
