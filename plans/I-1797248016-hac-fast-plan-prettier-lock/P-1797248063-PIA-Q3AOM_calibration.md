# Plan Calibration Report: P-1797248063-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797248016-hac-fast-plan-prettier-lock/P-1797248063-PIA-Q3AOM.md`](P-1797248063-PIA-Q3AOM.md)
- **Execution ID:** `E-1797248378-PIA-Q3AOM`
- **Execution Branch:** `I-1797248016-hac-fast-plan-prettier-lock/P-1797248063-PIA-Q3AOM/E-1797248378-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797248016-hac-fast-plan-prettier-lock/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-14T12:55:35.000Z`
- **Evaluated Commit SHA:** `977091a295b2e11ff32eeb150ecbfd875e8275d1`
- **Base SHA:** `62953b995c7904457470c6701d78aa3be5fba32e`
- **Merge-Base SHA:** `62953b995c7904457470c6701d78aa3be5fba32e`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1216.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.00`             | `0.68`            | `0.32`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `2.00`             | `1.70`            | `0.30`                                | High (≤ 1.0)    | Highly Accurate            |
| **Learning Value**                                 | `10.00`            | `10.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `38.70`            | `43.10`           | `4.40`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `38.70`            | `43.10`           | `4.40`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|1.00 - 0.68| = 0.32$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|2.00 - 1.70| = 0.30$
- **Learning Value Error:** $|10.00 - 10.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 40.0 + 0.5 \times 10.0 - 0.3 \times 1.00 - 2.00 = 38.70$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 10.0 - 0.3 \times 0.68 - 1.70 = 43.10$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 10.0 - 0.3 \times 0.68 - 1.70 = 43.10$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +4.40$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.1` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797248063-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 0.30$). The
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
- **Review iterations:** `2` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
