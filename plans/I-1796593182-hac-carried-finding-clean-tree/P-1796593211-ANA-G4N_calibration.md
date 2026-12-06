# Plan Calibration Report: P-1796593211-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796593182-hac-carried-finding-clean-tree/P-1796593211-ANA-G4N.md`](P-1796593211-ANA-G4N.md)
- **Execution ID:** `E-1796593680-ANA-G4N`
- **Execution Branch:** `I-1796593182-hac-carried-finding-clean-tree/P-1796593211-ANA-G4N/E-1796593680-ANA-G4N/_`
- **Intent Branch:** `I-1796593182-hac-carried-finding-clean-tree/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-06T22:17:52.000Z`
- **Evaluated Commit SHA:** `f46822d4cbca01f855956104b0c25825d50188e6`
- **Base SHA:** `7e53be53810f9068fd888cfb449cc06052456e1d`
- **Merge-Base SHA:** `7e53be53810f9068fd888cfb449cc06052456e1d`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.31`             | `0.57`            | `2.74`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.50`            | `8.92`            | `1.58`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `71.41`            | `73.66`           | `2.25`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `71.41`            | `73.66`           | `2.25`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|3.31 - 0.57| = 2.74$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|10.50 - 8.92| = 1.58$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 80.0 + 0.5 \times 5.5 - 0.3 \times 3.31 - 10.50 + 12.15 = 71.41$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 5.5 - 0.3 \times 0.57 - 8.92 = 73.66$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 5.5 - 0.3 \times 0.57 - 8.92 = 73.66$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.25$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.8` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796593211-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.58$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
