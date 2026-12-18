# Plan Calibration Report: P-1797555857-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797555819-hac-consolidated-verify/P-1797555857-PIA-Q3AOM.md`](P-1797555857-PIA-Q3AOM.md)
- **Execution ID:** `E-1797556805-PIA-Q3AOM`
- **Execution Branch:** `I-1797555819-hac-consolidated-verify/P-1797555857-PIA-Q3AOM/E-1797556805-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797555819-hac-consolidated-verify/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T03:45:14.000Z`
- **Evaluated Commit SHA:** `f11a943f203a236d82abee84cf53ffbcb8a86240`
- **Base SHA:** `dd35ad90be73fff5e03739a9bf5624df6ce3039c`
- **Merge-Base SHA:** `f0f7afe3c5a7fe7d306b402101f039457c696d86`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `f0f7afe3c5a7fe7d306b402101f039457c696d86` with the target
  branch)
- **Execution Duration:** `3591.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.80`             | `1.00`            | `0.20`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `10.80`            | `1.39`            | `9.41`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `32.00`            | `27.20`           | `4.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.40`             | `3.40`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `23.88`            | `36.08`           | `12.20`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `23.88`            | `36.08`           | `12.20`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.80 - 1.00| = 0.20$
- **Entropy Error:** $|10.80 - 1.39| = 9.41$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|32.00 - 27.20| = 4.80$
- **Learning Value Error:** $|3.40 - 3.40| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.80 \times 62.0 + 0.5 \times 3.4 - 0.3 \times 10.80 - 32.00 + 7.82 = 23.88$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 3.4 - 0.3 \times 1.39 - 27.20 = 36.08$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 3.4 - 0.3 \times 1.39 - 27.20 = 36.08$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +12.20$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.5` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797555857-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.20$, $cost\_error = 4.80$). The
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
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
