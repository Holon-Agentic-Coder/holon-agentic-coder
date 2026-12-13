# Plan Calibration Report: P-1797197856-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797197820-hac-flow-run-lock-cleanup-v2/P-1797197856-PIA-Q3AOM.md`](P-1797197856-PIA-Q3AOM.md)
- **Execution ID:** `E-1797198315-PIA-Q3AOM`
- **Execution Branch:** `I-1797197820-hac-flow-run-lock-cleanup-v2/P-1797197856-PIA-Q3AOM/E-1797198315-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797197820-hac-flow-run-lock-cleanup-v2/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-13T23:04:06.000Z`
- **Evaluated Commit SHA:** `87ede70ea15491d77a8d381c61bd1fbd1c9a0764`
- **Base SHA:** `2e47aae9889e02899e6e33b39febefd6d70dfc19`
- **Merge-Base SHA:** `2e47aae9889e02899e6e33b39febefd6d70dfc19`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `2e47aae9889e02899e6e33b39febefd6d70dfc19` with the target
  branch)
- **Execution Duration:** `2139.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.94`             | `1.00`            | `0.06`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `4.60`             | `0.95`            | `3.65`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `24.00`            | `24.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `1.00`             | `0.85`            | `0.15`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `35.98`            | `24.36`           | `11.62`                               | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `35.98`            | `24.36`           | `11.62`                               | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.94 - 1.00| = 0.06$
- **Entropy Error:** $|4.60 - 0.95| = 3.65$
- **Impact Error:** $|24.00 - 24.00| = 0.00$
- **Cost Error:** $|1.00 - 0.85| = 0.15$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.94 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 4.60 - 1.00 + 14.30 = 35.98$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 0.95 - 0.85 = 24.36$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 0.95 - 0.85 = 24.36$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -11.62$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.0` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797197856-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.06$, $cost\_error = 0.15$). The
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
- **Pipeline runs:** `2`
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
