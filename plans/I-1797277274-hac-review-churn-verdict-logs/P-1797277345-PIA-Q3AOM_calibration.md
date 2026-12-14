# Plan Calibration Report: P-1797277345-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797277274-hac-review-churn-verdict-logs/P-1797277345-PIA-Q3AOM.md`](P-1797277345-PIA-Q3AOM.md)
- **Execution ID:** `E-1797278494-PIA-Q3AOM`
- **Execution Branch:** `I-1797277274-hac-review-churn-verdict-logs/P-1797277345-PIA-Q3AOM/E-1797278494-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797277274-hac-review-churn-verdict-logs/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-14T20:45:56.000Z`
- **Evaluated Commit SHA:** `88c2189b99d0d231f02df9f3c58e36e8f41063cb`
- **Base SHA:** `5c90dfe385b39eece6c2522d6b31f14eb4978e8a`
- **Merge-Base SHA:** `5c90dfe385b39eece6c2522d6b31f14eb4978e8a`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `5c90dfe385b39eece6c2522d6b31f14eb4978e8a` with the target
  branch)
- **Execution Duration:** `1887.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.00`             | `0.61`            | `0.39`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `2.00`             | `1.70`            | `0.30`                                | High (≤ 1.0)    | Highly Accurate            |
| **Learning Value**                                 | `10.00`            | `10.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `38.70`            | `43.12`           | `4.42`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `38.70`            | `43.12`           | `4.42`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|1.00 - 0.61| = 0.39$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|2.00 - 1.70| = 0.30$
- **Learning Value Error:** $|10.00 - 10.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 40.0 + 0.5 \times 10.0 - 0.3 \times 1.00 - 2.00 = 38.70$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 10.0 - 0.3 \times 0.61 - 1.70 = 43.12$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 10.0 - 0.3 \times 0.61 - 1.70 = 43.12$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +4.42$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.9` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797277345-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 0.30$). The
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
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
