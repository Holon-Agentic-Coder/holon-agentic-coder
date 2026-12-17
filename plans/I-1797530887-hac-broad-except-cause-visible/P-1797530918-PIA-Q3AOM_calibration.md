# Plan Calibration Report: P-1797530918-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797530887-hac-broad-except-cause-visible/P-1797530918-PIA-Q3AOM.md`](P-1797530918-PIA-Q3AOM.md)
- **Execution ID:** `E-1797531466-PIA-Q3AOM`
- **Execution Branch:** `I-1797530887-hac-broad-except-cause-visible/P-1797530918-PIA-Q3AOM/E-1797531466-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797530887-hac-broad-except-cause-visible/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T21:37:43.000Z`
- **Evaluated Commit SHA:** `c93f57e91366623b878fd8d3efd4b1d1a559dbd2`
- **Base SHA:** `18e4279e722fd00716c65c4464d24c7f6d50d274`
- **Merge-Base SHA:** `18e4279e722fd00716c65c4464d24c7f6d50d274`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `3797.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `10.60`            | `1.78`            | `8.82`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `26.00`            | `22.10`           | `3.90`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `31.44`            | `40.87`           | `9.43`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `31.44`            | `40.87`           | `9.43`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|10.60 - 1.78| = 8.82$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|26.00 - 22.10| = 3.90$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 62.0 + 0.5 \times 3.0 - 0.3 \times 10.60 - 26.00 + 8.28 = 31.44$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 3.0 - 0.3 \times 1.78 - 22.10 = 40.87$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 3.0 - 0.3 \times 1.78 - 22.10 = 40.87$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.43$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.8` (20 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797530918-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 3.90$). The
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

- **Full reviews:** `2`
- **Scoped reviews:** `4`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `5`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `6` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 25 changed file(s).

- Changed files checked: 25
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
