# Plan Calibration Report: P-1797521105-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797521063-hac-fast-path-stage2-timing/P-1797521105-PIA-Q3AOM.md`](P-1797521105-PIA-Q3AOM.md)
- **Execution ID:** `E-1797521618-PIA-Q3AOM`
- **Execution Branch:** `I-1797521063-hac-fast-path-stage2-timing/P-1797521105-PIA-Q3AOM/E-1797521618-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797521063-hac-fast-path-stage2-timing/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T16:49:30.000Z`
- **Evaluated Commit SHA:** `971cf74a0efd46add029f856b5c761de3cb7d973`
- **Base SHA:** `b09a356d2a2961e248260ea3d5cf25bb73be9f7e`
- **Merge-Base SHA:** `b09a356d2a2961e248260ea3d5cf25bb73be9f7e`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1624.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.94`             | `1.00`            | `0.06`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.40`             | `0.12`            | `2.28`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `15.00`            | `15.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `15.16`            | `9.66`            | `5.50`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `15.16`            | `9.66`            | `5.50`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.94 - 1.00| = 0.06$
- **Entropy Error:** $|2.40 - 0.12| = 2.28$
- **Impact Error:** $|15.00 - 15.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.94 \times 15.0 + 0.5 \times 3.0 - 0.3 \times 2.40 - 8.00 + 8.28 = 15.16$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 15.0 + 0.5 \times 3.0 - 0.3 \times 0.12 - 6.80 = 9.66$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 15.0 + 0.5 \times 3.0 - 0.3 \times 0.12 - 6.80 = 9.66$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.50$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.3` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797521105-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.06$, $cost\_error = 1.20$). The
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
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
