# Plan Calibration Report: P-1797674173-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797673497-hac-flow-runs-list-attach-stop/P-1797674173-PIA-Q3AOM.md`](P-1797674173-PIA-Q3AOM.md)
- **Execution ID:** `E-1797680816-PIA-Q3AOM`
- **Execution Branch:** `I-1797673497-hac-flow-runs-list-attach-stop/P-1797674173-PIA-Q3AOM/E-1797680816-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797673497-hac-flow-runs-list-attach-stop/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T12:41:15.000Z`
- **Evaluated Commit SHA:** `ddafd94e2331bdfe6621582f1a2e0004c6104f8a`
- **Base SHA:** `bd6db8309719155b9d5d1fd5d308133553fff903`
- **Merge-Base SHA:** `bd6db8309719155b9d5d1fd5d308133553fff903`
- **Merged Commits:** `5`
- **Patch Size Base:** `target_merge_base` (merge-base `bd6db8309719155b9d5d1fd5d308133553fff903` with the target
  branch)
- **Execution Duration:** `1110.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.50`             | `1.22`            | `5.28`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `53.83`            | `51.23`           | `2.60`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `53.83`            | `51.23`           | `2.60`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|6.50 - 1.22| = 5.28$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 62.0 + 0.5 \times 3.0 - 0.3 \times 6.50 - 14.00 + 13.72 = 53.83$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 3.0 - 0.3 \times 1.22 - 11.90 = 51.23$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 3.0 - 0.3 \times 1.22 - 11.90 = 51.23$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.60$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.9` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797674173-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 2.10$). The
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

- **Full reviews:** `3`
- **Scoped reviews:** `4`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `5`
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
