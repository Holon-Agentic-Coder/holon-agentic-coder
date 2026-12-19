# Plan Calibration Report: P-1797614680-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797614525-hac-no-empty-model-default/P-1797614680-PIA-Q3AOM.md`](P-1797614680-PIA-Q3AOM.md)
- **Execution ID:** `E-1797614905-PIA-Q3AOM`
- **Execution Branch:** `I-1797614525-hac-no-empty-model-default/P-1797614680-PIA-Q3AOM/E-1797614905-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797614525-hac-no-empty-model-default/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T18:42:46.000Z`
- **Evaluated Commit SHA:** `d352097611dd094a2c1ffea44c374606870a0f3d`
- **Base SHA:** `e463ff3871b8337f7f215642f78eaa80cbcd805e`
- **Merge-Base SHA:** `e463ff3871b8337f7f215642f78eaa80cbcd805e`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `e463ff3871b8337f7f215642f78eaa80cbcd805e` with the target
  branch)
- **Execution Duration:** `1927.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.80`             | `1.00`            | `0.20`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.00`             | `0.34`            | `4.66`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `35.41`            | `41.35`           | `5.94`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `35.41`            | `41.35`           | `5.94`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.80 - 1.00| = 0.20$
- **Entropy Error:** $|5.00 - 0.34| = 4.66$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.80 \times 55.0 + 0.5 \times 3.5 - 0.3 \times 5.00 - 18.00 + 9.16 = 35.41$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 3.5 - 0.3 \times 0.34 - 15.30 = 41.35$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 3.5 - 0.3 \times 0.34 - 15.30 = 41.35$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.94$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.0` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797614680-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.20$, $cost\_error = 2.70$). The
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
