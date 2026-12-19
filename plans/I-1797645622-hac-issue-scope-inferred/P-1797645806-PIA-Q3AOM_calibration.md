# Plan Calibration Report: P-1797645806-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797645622-hac-issue-scope-inferred/P-1797645806-PIA-Q3AOM.md`](P-1797645806-PIA-Q3AOM.md)
- **Execution ID:** `E-1797646104-PIA-Q3AOM`
- **Execution Branch:** `I-1797645622-hac-issue-scope-inferred/P-1797645806-PIA-Q3AOM/E-1797646104-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797645622-hac-issue-scope-inferred/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T03:06:47.000Z`
- **Evaluated Commit SHA:** `b5d6d0252f16cfe0b0bc4ce588ac8b3eb3a67833`
- **Base SHA:** `e3e83fe6c57e4b6327ef87c6e5aa6cdef82f7d0b`
- **Merge-Base SHA:** `e3e83fe6c57e4b6327ef87c6e5aa6cdef82f7d0b`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `e3e83fe6c57e4b6327ef87c6e5aa6cdef82f7d0b` with the target
  branch)
- **Execution Duration:** `1771.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.60`             | `0.58`            | `6.02`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `35.00`            | `29.75`           | `5.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.20`             | `2.20`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `29.45`            | `31.18`           | `1.73`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `29.45`            | `31.18`           | `1.73`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|6.60 - 0.58| = 6.02$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|35.00 - 29.75| = 5.25$
- **Learning Value Error:** $|2.20 - 2.20| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 60.0 + 0.5 \times 2.2 - 0.3 \times 6.60 - 35.00 + 13.72 = 29.45$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 2.2 - 0.3 \times 0.58 - 29.75 = 31.18$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 2.2 - 0.3 \times 0.58 - 29.75 = 31.18$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.73$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.8` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797645806-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 5.25$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
