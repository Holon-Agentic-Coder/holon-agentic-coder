# Plan Calibration Report: P-1797565654-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797565621-hac-slot-orchestrator-core/P-1797565654-PIA-Q3AOM.md`](P-1797565654-PIA-Q3AOM.md)
- **Execution ID:** `E-1797566336-PIA-Q3AOM`
- **Execution Branch:** `I-1797565621-hac-slot-orchestrator-core/P-1797565654-PIA-Q3AOM/E-1797566336-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797565621-hac-slot-orchestrator-core/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T16:22:17.000Z`
- **Evaluated Commit SHA:** `7746c6d719b307de662bd9e41f01b5f4f3951dae`
- **Base SHA:** `8ddcfca27295ddea5a87a0af5fb1e6964e6c5104`
- **Merge-Base SHA:** `8ddcfca27295ddea5a87a0af5fb1e6964e6c5104`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `8ddcfca27295ddea5a87a0af5fb1e6964e6c5104` with the target
  branch)
- **Execution Duration:** `3725.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.60`             | `1.00`            | `0.40`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `13.00`            | `3.04`            | `9.96`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `38.56`            | `68.84`           | `30.28`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `38.56`            | `68.84`           | `30.28`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.60 - 1.00| = 0.40$
- **Entropy Error:** $|13.00 - 3.04| = 9.96$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.60 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 13.00 - 15.00 + 6.96 = 38.56$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 3.04 - 12.75 = 68.84$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 3.04 - 12.75 = 68.84$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +30.28$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (17 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797565654-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.40$, $cost\_error = 2.25$). The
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
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `3`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `5` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 22 changed file(s).

- Changed files checked: 22
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
