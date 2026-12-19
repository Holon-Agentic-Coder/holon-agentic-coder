# Plan Calibration Report: P-1797671920-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797671727-hac-stage-metrics-summary/P-1797671920-PIA-Q3AOM.md`](P-1797671920-PIA-Q3AOM.md)
- **Execution ID:** `E-1797672514-PIA-Q3AOM`
- **Execution Branch:** `I-1797671727-hac-stage-metrics-summary/P-1797671920-PIA-Q3AOM/E-1797672514-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797671727-hac-stage-metrics-summary/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T10:22:32.000Z`
- **Evaluated Commit SHA:** `1f2da9ac9bf701108207c54693833d114cf84187`
- **Base SHA:** `af556c0cddc7a399a776e49c75fd0264ab76ae8f`
- **Merge-Base SHA:** `333e67a4438f9a4462ff1473995c1445652e3027`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `333e67a4438f9a4462ff1473995c1445652e3027` with the target
  branch)
- **Execution Duration:** `1941.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.40`             | `1.24`            | `6.16`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `58.00`            | `58.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `40.00`            | `34.00`           | `6.00`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `24.08`            | `25.63`           | `1.55`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `24.08`            | `25.63`           | `1.55`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|7.40 - 1.24| = 6.16$
- **Impact Error:** $|58.00 - 58.00| = 0.00$
- **Cost Error:** $|40.00 - 34.00| = 6.00$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 58.0 + 0.5 \times 4.0 - 0.3 \times 7.40 - 40.00 + 13.26 = 24.08$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 58.0 + 0.5 \times 4.0 - 0.3 \times 1.24 - 34.00 = 25.63$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 58.0 + 0.5 \times 4.0 - 0.3 \times 1.24 - 34.00 = 25.63$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.55$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.0` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797671920-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 6.00$). The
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
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
