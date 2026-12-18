# Plan Calibration Report: P-1797585242-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797585213-hac-review-iteration-ids/P-1797585242-PIA-Q3AOM.md`](P-1797585242-PIA-Q3AOM.md)
- **Execution ID:** `E-1797585697-PIA-Q3AOM`
- **Execution Branch:** `I-1797585213-hac-review-iteration-ids/P-1797585242-PIA-Q3AOM/E-1797585697-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797585213-hac-review-iteration-ids/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T10:02:44.000Z`
- **Evaluated Commit SHA:** `95ed1c5ea31638d983f49513ba20775cff1830dc`
- **Base SHA:** `a72f3ea64fc5d71766b9ceecd8bc9135388fa499`
- **Merge-Base SHA:** `a72f3ea64fc5d71766b9ceecd8bc9135388fa499`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `a72f3ea64fc5d71766b9ceecd8bc9135388fa499` with the target
  branch)
- **Execution Duration:** `1084.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.40`             | `0.49`            | `7.91`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `28.50`            | `24.22`           | `4.28`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `17.29`            | `22.38`           | `5.09`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `17.29`            | `22.38`           | `5.09`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|8.40 - 0.49| = 7.91$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|28.50 - 24.22| = 4.28$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 45.0 + 0.5 \times 3.5 - 0.3 \times 8.40 - 28.50 + 6.05 = 17.29$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 3.5 - 0.3 \times 0.49 - 24.22 = 22.38$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 3.5 - 0.3 \times 0.49 - 24.22 = 22.38$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.09$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.5` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797585242-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 4.28$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `83.3%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json`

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
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
