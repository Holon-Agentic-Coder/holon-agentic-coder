# Plan Calibration Report: P-1797077828-PIA-Q3AOM

- **Plan Reference:** [`plans/I-1797077809-hac-plan-touch-set-dir/P-1797077828-PIA-Q3AOM.md`](P-1797077828-PIA-Q3AOM.md)
- **Execution ID:** `E-1797078077-PIA-Q3AOM`
- **Execution Branch:** `I-1797077809-hac-plan-touch-set-dir/P-1797077828-PIA-Q3AOM/E-1797078077-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797077809-hac-plan-touch-set-dir/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-12T14:14:40.000Z`
- **Evaluated Commit SHA:** `edc0559902e43457f66057c4af688bbe348f286a`
- **Base SHA:** `9c11abbdf86b541921be2a1fe86eed47b12dd827`
- **Merge-Base SHA:** `9c11abbdf86b541921be2a1fe86eed47b12dd827`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1039.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `3.60`             | `0.41`            | `3.19`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `42.00`            | `42.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `2.00`             | `1.70`            | `0.30`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `51.72`            | `42.18`           | `9.54`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `51.72`            | `42.18`           | `9.54`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|3.60 - 0.41| = 3.19$
- **Impact Error:** $|42.00 - 42.00| = 0.00$
- **Cost Error:** $|2.00 - 1.70| = 0.30$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 42.0 + 0.5 \times 4.0 - 0.3 \times 3.60 - 2.00 + 15.00 = 51.72$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 42.0 + 0.5 \times 4.0 - 0.3 \times 0.41 - 1.70 = 42.18$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 42.0 + 0.5 \times 4.0 - 0.3 \times 0.41 - 1.70 = 42.18$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -9.54$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.2` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797077828-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 0.30$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `4`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `4` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
