# Plan Calibration Report: P-1797205655-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797205612-hac-split-entrypoint-review-loop/P-1797205655-PIA-Q3AOM.md`](P-1797205655-PIA-Q3AOM.md)
- **Execution ID:** `E-1797206256-PIA-Q3AOM`
- **Execution Branch:** `I-1797205612-hac-split-entrypoint-review-loop/P-1797205655-PIA-Q3AOM/E-1797206256-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797205612-hac-split-entrypoint-review-loop/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-14T01:26:55.000Z`
- **Evaluated Commit SHA:** `de260364bbe37f0679fefa351924547d819e1198`
- **Base SHA:** `65f63bbcacd54cbadd3b36495444d6e3fbbee130`
- **Merge-Base SHA:** `65f63bbcacd54cbadd3b36495444d6e3fbbee130`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `3025.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.40`             | `2.72`            | `0.32`                                | High (≤ 1.0)    | Underestimated Risk        |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.50`             | `8.07`            | `1.43`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `36.04`            | `33.61`           | `2.43`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `36.04`            | `33.61`           | `2.43`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|2.40 - 2.72| = 0.32$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|9.50 - 8.07| = 1.43$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 40.0 + 0.5 \times 5.0 - 0.3 \times 2.40 - 9.50 + 8.56 = 36.04$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 5.0 - 0.3 \times 2.72 - 8.07 = 33.61$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 5.0 - 0.3 \times 2.72 - 8.07 = 33.61$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.43$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `8.9` (14 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797205655-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 1.43$). The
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
- **Review iterations:** `2` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 19 changed file(s).

- Changed files checked: 19
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
