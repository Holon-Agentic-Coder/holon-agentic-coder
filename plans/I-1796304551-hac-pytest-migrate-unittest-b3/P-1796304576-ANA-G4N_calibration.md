# Plan Calibration Report: P-1796304576-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796304551-hac-pytest-migrate-unittest-b3/P-1796304576-ANA-G4N.md`](P-1796304576-ANA-G4N.md)
- **Execution ID:** `E-1796304905-ANA-G4N`
- **Execution Branch:** `I-1796304551-hac-pytest-migrate-unittest-b3/P-1796304576-ANA-G4N/E-1796304905-ANA-G4N/_`
- **Intent Branch:** `I-1796304551-hac-pytest-migrate-unittest-b3/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T14:40:27.000Z`
- **Evaluated Commit SHA:** `68cd100731ab8a4604c233b54a67a6f789c4f759`
- **Base SHA:** `1e56a02d65b3ed5ba6751c245d92eabaa88feaba`
- **Merge-Base SHA:** `1e56a02d65b3ed5ba6751c245d92eabaa88feaba`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.24`             | `2.05`            | `2.19`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `76.00`            | `76.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.70`             | `1.70`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `47.14`            | `64.33`           | `17.19`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `47.14`            | `64.33`           | `17.19`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|4.24 - 2.05| = 2.19$
- **Impact Error:** $|76.00 - 76.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|1.70 - 1.70| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 76.0 + 0.5 \times 1.7 - 0.3 \times 4.24 - 14.00 = 47.14$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 76.0 + 0.5 \times 1.7 - 0.3 \times 2.05 - 11.90 = 64.33$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 76.0 + 0.5 \times 1.7 - 0.3 \times 2.05 - 11.90 = 64.33$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +17.19$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.7` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796304576-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 2.10$). The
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

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 3 docstring(s) and removed 7
comment(s) across 15 changed file(s).

- Changed files checked: 15
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 3
- Removed comments (not '# why:'): 7
