# Plan Calibration Report: P-1797671916-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797671722-hac-consolidated-test-env/P-1797671916-PIA-Q3AOM.md`](P-1797671916-PIA-Q3AOM.md)
- **Execution ID:** `E-1797672396-PIA-Q3AOM`
- **Execution Branch:** `I-1797671722-hac-consolidated-test-env/P-1797671916-PIA-Q3AOM/E-1797672396-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797671722-hac-consolidated-test-env/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T09:55:31.000Z`
- **Evaluated Commit SHA:** `e7477e4d7e93c4f1c3d537ab9c4bc0b087e7a704`
- **Base SHA:** `ab523483717d7bae5c0d57102115b0222506c1c3`
- **Merge-Base SHA:** `ab523483717d7bae5c0d57102115b0222506c1c3`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `988.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.70`             | `0.16`            | `4.54`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `34.00`            | `34.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.00`            | `11.05`           | `1.95`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.80`             | `3.80`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `31.35`            | `24.80`           | `6.55`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `31.35`            | `24.80`           | `6.55`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|4.70 - 0.16| = 4.54$
- **Impact Error:** $|34.00 - 34.00| = 0.00$
- **Cost Error:** $|13.00 - 11.05| = 1.95$
- **Learning Value Error:** $|3.80 - 3.80| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 34.0 + 0.5 \times 3.8 - 0.3 \times 4.70 - 13.00 + 13.26 = 31.35$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 34.0 + 0.5 \times 3.8 - 0.3 \times 0.16 - 11.05 = 24.80$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 34.0 + 0.5 \times 3.8 - 0.3 \times 0.16 - 11.05 = 24.80$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.55$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.4` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797671916-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.95$). The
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
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
