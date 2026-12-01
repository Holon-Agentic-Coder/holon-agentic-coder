# Plan Calibration Report: P-1795819248-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1795819225-hac-restore-why-launcher-batch/P-1795819248-ANA-G4N-2.md`](P-1795819248-ANA-G4N-2.md)
- **Execution ID:** `E-1795823688-ANA-G4N`
- **Execution Branch:** `I-1795819225-hac-restore-why-launcher-batch/P-1795819248-ANA-G4N-2/E-1795823688-ANA-G4N/_`
- **Intent Branch:** `I-1795819225-hac-restore-why-launcher-batch/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-01T00:54:16.000Z`
- **Evaluated Commit SHA:** `1ee89bd9f095a5b9fa571fc46f548b797b59aa7e`
- **Base SHA:** `148b0c90c90ca4e938bbd495bc2c4f3d64a65e68`
- **Merge-Base SHA:** `148b0c90c90ca4e938bbd495bc2c4f3d64a65e68`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `148b0c90c90ca4e938bbd495bc2c4f3d64a65e68` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.38`             | `0.48`            | `1.90`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `48.00`            | `48.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.00`             | `5.95`            | `1.05`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `37.20`            | `42.66`           | `5.46`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `37.20`            | `42.66`           | `5.46`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|2.38 - 0.48| = 1.90$
- **Impact Error:** $|48.00 - 48.00| = 0.00$
- **Cost Error:** $|7.00 - 5.95| = 1.05$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 48.0 + 0.5 \times 1.5 - 0.3 \times 2.38 - 7.00 = 37.20$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 48.0 + 0.5 \times 1.5 - 0.3 \times 0.48 - 5.95 = 42.66$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 48.0 + 0.5 \times 1.5 - 0.3 \times 0.48 - 5.95 = 42.66$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.46$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.5` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1795819248-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 1.05$). The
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

- **Full reviews:** `4`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `4`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
