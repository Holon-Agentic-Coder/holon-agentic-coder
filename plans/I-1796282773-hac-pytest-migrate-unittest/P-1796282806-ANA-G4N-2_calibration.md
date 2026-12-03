# Plan Calibration Report: P-1796282806-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1796282773-hac-pytest-migrate-unittest/P-1796282806-ANA-G4N-2.md`](P-1796282806-ANA-G4N-2.md)
- **Execution ID:** `E-1796283124-ANA-G4N`
- **Execution Branch:** `I-1796282773-hac-pytest-migrate-unittest/P-1796282806-ANA-G4N-2/E-1796283124-ANA-G4N/_`
- **Intent Branch:** `I-1796282773-hac-pytest-migrate-unittest/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T07:58:43.000Z`
- **Evaluated Commit SHA:** `ba74eb67ba4d5f743068aff72ec0ee3baa8666fb`
- **Base SHA:** `a0c12178cd621f312a675524e310c10cffe72f85`
- **Merge-Base SHA:** `a0c12178cd621f312a675524e310c10cffe72f85`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.87`             | `1.00`            | `0.13`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.63`             | `1.59`            | `3.04`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.70`             | `1.70`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `37.66`            | `48.47`           | `10.81`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `37.66`            | `48.47`           | `10.81`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.87 - 1.00| = 0.13$
- **Entropy Error:** $|4.63 - 1.59| = 3.04$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|1.70 - 1.70| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.87 \times 60.0 + 0.5 \times 1.7 - 0.3 \times 4.63 - 14.00 = 37.66$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 1.7 - 0.3 \times 1.59 - 11.90 = 48.47$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 1.7 - 0.3 \times 1.59 - 11.90 = 48.47$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +10.81$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.2` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796282806-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.13$, $cost\_error = 2.10$). The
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

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 3
comment(s) across 15 changed file(s).

- Changed files checked: 15
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 3
