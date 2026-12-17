# Plan Calibration Report: P-1797491193-PIA-Q3AOM-2

- **Plan Reference:**
  [`plans/I-1797491164-hac-survival-ceiling-rule/P-1797491193-PIA-Q3AOM-2.md`](P-1797491193-PIA-Q3AOM-2.md)
- **Execution ID:** `E-1797491614-PIA-Q3AOM`
- **Execution Branch:** `I-1797491164-hac-survival-ceiling-rule/P-1797491193-PIA-Q3AOM-2/E-1797491614-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797491164-hac-survival-ceiling-rule/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T07:48:42.000Z`
- **Evaluated Commit SHA:** `9cdaad30ebaa5779011efe6f543a371b5a718eec`
- **Base SHA:** `27b8639f67b313142dd5ae344ffd0fcdae889599`
- **Merge-Base SHA:** `27b8639f67b313142dd5ae344ffd0fcdae889599`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1186.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.20`             | `0.36`            | `3.84`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `14.00`            | `14.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `12.02`            | `7.74`            | `4.28`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `12.02`            | `7.74`            | `4.28`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|4.20 - 0.36| = 3.84$
- **Impact Error:** $|14.00 - 14.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 14.0 + 0.5 \times 3.0 - 0.3 \times 4.20 - 9.00 + 8.18 = 12.02$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 14.0 + 0.5 \times 3.0 - 0.3 \times 0.36 - 7.65 = 7.74$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 14.0 + 0.5 \times 3.0 - 0.3 \times 0.36 - 7.65 = 7.74$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.28$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.1` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797491193-PIA-Q3AOM-2` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.35$). The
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
