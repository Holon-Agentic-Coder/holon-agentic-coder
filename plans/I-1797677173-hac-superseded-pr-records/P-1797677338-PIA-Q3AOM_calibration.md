# Plan Calibration Report: P-1797677338-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797677173-hac-superseded-pr-records/P-1797677338-PIA-Q3AOM.md`](P-1797677338-PIA-Q3AOM.md)
- **Execution ID:** `E-1797678024-PIA-Q3AOM`
- **Execution Branch:** `I-1797677173-hac-superseded-pr-records/P-1797677338-PIA-Q3AOM/E-1797678024-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797677173-hac-superseded-pr-records/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T11:30:22.000Z`
- **Evaluated Commit SHA:** `d449c1cc5965fb0c06a6e1840d8cd9f78baf6e89`
- **Base SHA:** `33aa05a0a39d005ff28623b3855f9c2a466eaf7e`
- **Merge-Base SHA:** `33aa05a0a39d005ff28623b3855f9c2a466eaf7e`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `33aa05a0a39d005ff28623b3855f9c2a466eaf7e` with the target
  branch)
- **Execution Duration:** `1211.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.00`             | `0.46`            | `3.54`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.50`            | `12.32`           | `2.18`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `53.06`            | `49.04`           | `4.02`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `53.06`            | `49.04`           | `4.02`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|4.00 - 0.46| = 3.54$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|14.50 - 12.32| = 2.18$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 60.0 + 0.5 \times 3.0 - 0.3 \times 4.00 - 14.50 + 13.26 = 53.06$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 3.0 - 0.3 \times 0.46 - 12.32 = 49.04$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 3.0 - 0.3 \times 0.46 - 12.32 = 49.04$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.02$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.4` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797677338-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 2.18$). The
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
