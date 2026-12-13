# Plan Calibration Report: P-1797169276-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797169258-hac-split-pipeline-execute/P-1797169276-PIA-Q3AOM.md`](P-1797169276-PIA-Q3AOM.md)
- **Execution ID:** `E-1797169879-PIA-Q3AOM`
- **Execution Branch:** `I-1797169258-hac-split-pipeline-execute/P-1797169276-PIA-Q3AOM/E-1797169879-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797169258-hac-split-pipeline-execute/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-13T15:04:08.000Z`
- **Evaluated Commit SHA:** `744d8be3fadd89e1b80d10d79b7d7d6a9d00d9d7`
- **Base SHA:** `08bafd214f3d540c3ecfa773bd3ac80f233763d1`
- **Merge-Base SHA:** `08bafd214f3d540c3ecfa773bd3ac80f233763d1`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `08bafd214f3d540c3ecfa773bd3ac80f233763d1` with the target
  branch)
- **Execution Duration:** `3341.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `8.00`             | `1.63`            | `6.37`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `44.00`            | `44.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `2.40`             | `2.04`            | `0.36`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `50.04`            | `42.97`           | `7.07`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `50.04`            | `42.97`           | `7.07`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|8.00 - 1.63| = 6.37$
- **Impact Error:** $|44.00 - 44.00| = 0.00$
- **Cost Error:** $|2.40 - 2.04| = 0.36$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 44.0 + 0.5 \times 3.0 - 0.3 \times 8.00 - 2.40 + 14.62 = 50.04$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 44.0 + 0.5 \times 3.0 - 0.3 \times 1.63 - 2.04 = 42.97$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 44.0 + 0.5 \times 3.0 - 0.3 \times 1.63 - 2.04 = 42.97$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -7.07$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.3` (12 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797169276-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 0.36$). The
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
- **Review iterations:** `1` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 17 changed file(s).

- Changed files checked: 17
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
