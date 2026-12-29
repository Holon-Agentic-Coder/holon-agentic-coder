# Plan Calibration Report: P-1797813515-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797813465-hac-main-red-event-hub-error/P-1797813515-PIA-Q3AOM.md`](P-1797813515-PIA-Q3AOM.md)
- **Execution ID:** `E-1797813670-PIA-Q3AOM`
- **Execution Branch:** `I-1797813465-hac-main-red-event-hub-error/P-1797813515-PIA-Q3AOM/E-1797813670-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797813465-hac-main-red-event-hub-error/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-21T00:58:53.000Z`
- **Evaluated Commit SHA:** `daabab0b8b82ba990648e74327125fc9cbd2ee2c`
- **Base SHA:** `f4169b6a68669a9c932e372c823f74e8c51058e6`
- **Merge-Base SHA:** `f4169b6a68669a9c932e372c823f74e8c51058e6`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `554.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.93`             | `1.00`            | `0.07`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.20`             | `0.42`            | `2.78`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `59.18`            | `55.22`           | `3.96`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `59.18`            | `55.22`           | `3.96`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.93 - 1.00| = 0.07$
- **Entropy Error:** $|3.20 - 0.42| = 2.78$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.93 \times 62.0 + 0.5 \times 2.0 - 0.3 \times 3.20 - 9.00 + 10.48 = 59.18$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 2.0 - 0.3 \times 0.42 - 7.65 = 55.22$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 2.0 - 0.3 \times 0.42 - 7.65 = 55.22$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -3.96$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.3` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797813515-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.07$, $cost\_error = 1.35$). The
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
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
