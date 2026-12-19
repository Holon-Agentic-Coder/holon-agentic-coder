# Plan Calibration Report: P-1797632354-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797632169-hac-no-empty-model-default/P-1797632354-PIA-Q3AOM.md`](P-1797632354-PIA-Q3AOM.md)
- **Execution ID:** `E-1797632636-PIA-Q3AOM`
- **Execution Branch:** `I-1797632169-hac-no-empty-model-default/P-1797632354-PIA-Q3AOM/E-1797632636-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797632169-hac-no-empty-model-default/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T22:58:13.000Z`
- **Evaluated Commit SHA:** `d880074b64c4d6ca8e688b29512a55e4798292e2`
- **Base SHA:** `a787c6e3dc61997ae74cc7484c39f94f934a9b9a`
- **Merge-Base SHA:** `a787c6e3dc61997ae74cc7484c39f94f934a9b9a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1495.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.94`             | `1.00`            | `0.06`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.20`             | `0.40`            | `5.80`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `32.00`            | `32.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.20`             | `3.20`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `25.94`            | `21.58`           | `4.36`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `25.94`            | `21.58`           | `4.36`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.94 - 1.00| = 0.06$
- **Entropy Error:** $|6.20 - 0.40| = 5.80$
- **Impact Error:** $|32.00 - 32.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.20 - 3.20| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.94 \times 32.0 + 0.5 \times 3.2 - 0.3 \times 6.20 - 14.00 + 10.12 = 25.94$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 32.0 + 0.5 \times 3.2 - 0.3 \times 0.40 - 11.90 = 21.58$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 32.0 + 0.5 \times 3.2 - 0.3 \times 0.40 - 11.90 = 21.58$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.36$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.2` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797632354-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.06$, $cost\_error = 2.10$). The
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
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
