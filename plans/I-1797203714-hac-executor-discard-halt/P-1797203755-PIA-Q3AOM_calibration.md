# Plan Calibration Report: P-1797203755-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797203714-hac-executor-discard-halt/P-1797203755-PIA-Q3AOM.md`](P-1797203755-PIA-Q3AOM.md)
- **Execution ID:** `E-1797204338-PIA-Q3AOM`
- **Execution Branch:** `I-1797203714-hac-executor-discard-halt/P-1797203755-PIA-Q3AOM/E-1797204338-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797203714-hac-executor-discard-halt/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-14T01:10:26.000Z`
- **Evaluated Commit SHA:** `7a60d72e9c033790c51969aeb6f0bf6bbd933e1d`
- **Base SHA:** `eeff91162688fa0a0e530204dde68df501803289`
- **Merge-Base SHA:** `eeff91162688fa0a0e530204dde68df501803289`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `eeff91162688fa0a0e530204dde68df501803289` with the target
  branch)
- **Execution Duration:** `1945.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.80`             | `1.00`            | `0.20`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `5.10`             | `1.36`            | `3.74`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `20.00`            | `20.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `2.70`             | `2.29`            | `0.41`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `23.05`            | `19.05`           | `4.00`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `23.05`            | `19.05`           | `4.00`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.80 - 1.00| = 0.20$
- **Entropy Error:** $|5.10 - 1.36| = 3.74$
- **Impact Error:** $|20.00 - 20.00| = 0.00$
- **Cost Error:** $|2.70 - 2.29| = 0.41$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.80 \times 20.0 + 0.5 \times 3.5 - 0.3 \times 5.10 - 2.70 + 9.53 = 23.05$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 20.0 + 0.5 \times 3.5 - 0.3 \times 1.36 - 2.29 = 19.05$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 20.0 + 0.5 \times 3.5 - 0.3 \times 1.36 - 2.29 = 19.05$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.00$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.4` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797203755-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.20$, $cost\_error = 0.41$). The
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
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
