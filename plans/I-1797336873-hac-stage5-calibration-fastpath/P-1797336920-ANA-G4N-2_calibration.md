# Plan Calibration Report: P-1797336920-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1797336873-hac-stage5-calibration-fastpath/P-1797336920-ANA-G4N-2.md`](P-1797336920-ANA-G4N-2.md)
- **Execution ID:** `E-1797342160-PIA-Q3AOM`
- **Execution Branch:** `I-1797336873-hac-stage5-calibration-fastpath/P-1797336920-ANA-G4N-2/E-1797342160-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797336873-hac-stage5-calibration-fastpath/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-15T14:54:38.000Z`
- **Evaluated Commit SHA:** `efbd4be96a352467204083e0b0f7dc0d7e2e34ff`
- **Base SHA:** `686644ec16d142f1249328af06e06b9e8f48937e`
- **Merge-Base SHA:** `686644ec16d142f1249328af06e06b9e8f48937e`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1031.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.90`             | `1.34`            | `3.56`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.50`            | `12.32`           | `2.18`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `7.50`             | `7.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `69.49`            | `81.03`           | `11.54`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `69.49`            | `81.03`           | `11.54`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|4.90 - 1.34| = 3.56$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|14.50 - 12.32| = 2.18$
- **Learning Value Error:** $|7.50 - 7.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 90.0 + 0.5 \times 7.5 - 0.3 \times 4.90 - 14.50 + 4.31 = 69.49$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 7.5 - 0.3 \times 1.34 - 12.32 = 81.03$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 7.5 - 0.3 \times 1.34 - 12.32 = 81.03$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +11.54$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.3` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797336920-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.18$). The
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
- **Review iterations:** `2` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
