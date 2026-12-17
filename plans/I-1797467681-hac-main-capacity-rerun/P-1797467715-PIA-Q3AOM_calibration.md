# Plan Calibration Report: P-1797467715-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797467681-hac-main-capacity-rerun/P-1797467715-PIA-Q3AOM.md`](P-1797467715-PIA-Q3AOM.md)
- **Execution ID:** `E-1797468346-PIA-Q3AOM`
- **Execution Branch:** `I-1797467681-hac-main-capacity-rerun/P-1797467715-PIA-Q3AOM/E-1797468346-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797467681-hac-main-capacity-rerun/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T03:53:39.000Z`
- **Evaluated Commit SHA:** `4468dfe9e48f70e8a39c0ce69ef56f0af059a39c`
- **Base SHA:** `ff630c099f07218eafb1034c067e4827b2c1a529`
- **Merge-Base SHA:** `ff630c099f07218eafb1034c067e4827b2c1a529`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `ff630c099f07218eafb1034c067e4827b2c1a529` with the target
  branch)
- **Execution Duration:** `1286.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.50`             | `0.82`            | `0.68`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.00`            | `10.20`           | `1.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `54.30`            | `51.30`           | `3.00`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `54.30`            | `51.30`           | `3.00`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|1.50 - 0.82| = 0.68$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|12.00 - 10.20| = 1.80$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 1.50 - 12.00 + 9.80 = 54.30$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 0.82 - 10.20 = 51.30$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 0.82 - 10.20 = 51.30$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -3.00$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.6` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797467715-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 1.80$). The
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

- **Full reviews:** `3`
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `4`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `7` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
