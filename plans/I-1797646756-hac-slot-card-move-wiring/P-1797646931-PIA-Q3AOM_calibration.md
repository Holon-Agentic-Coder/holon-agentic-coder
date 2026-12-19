# Plan Calibration Report: P-1797646931-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797646756-hac-slot-card-move-wiring/P-1797646931-PIA-Q3AOM.md`](P-1797646931-PIA-Q3AOM.md)
- **Execution ID:** `E-1797647356-PIA-Q3AOM`
- **Execution Branch:** `I-1797646756-hac-slot-card-move-wiring/P-1797646931-PIA-Q3AOM/E-1797647356-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797646756-hac-slot-card-move-wiring/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T03:46:31.000Z`
- **Evaluated Commit SHA:** `dcdae7e3cd2e6e0b9ab1007335a760dac792a707`
- **Base SHA:** `9956755d023600048b5f9fc9feaf23c1dfd02c0b`
- **Merge-Base SHA:** `05f6cb60a6aa34b73cd355e25074f4085b40d3c4`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `05f6cb60a6aa34b73cd355e25074f4085b40d3c4` with the target
  branch)
- **Execution Duration:** `3126.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.00`             | `0.82`            | `5.18`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `22.00`            | `18.70`           | `3.30`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `35.00`            | `35.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `53.62`            | `53.55`           | `0.08`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `53.62`            | `53.55`           | `0.08`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|6.00 - 0.82| = 5.18$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|22.00 - 18.70| = 3.30$
- **Learning Value Error:** $|35.00 - 35.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 55.0 + 0.5 \times 35.0 - 0.3 \times 6.00 - 22.00 + 13.17 = 53.62$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 35.0 - 0.3 \times 0.82 - 18.70 = 53.55$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 35.0 - 0.3 \times 0.82 - 18.70 = 53.55$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.08$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.6` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797646931-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 3.30$). The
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
