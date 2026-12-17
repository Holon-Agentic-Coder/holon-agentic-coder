# Plan Calibration Report: P-1797526784-PIA-Q3AOM

- **Plan Reference:** [`plans/I-1797526720-hac-ledger-order-check/P-1797526784-PIA-Q3AOM.md`](P-1797526784-PIA-Q3AOM.md)
- **Execution ID:** `E-1797527588-PIA-Q3AOM`
- **Execution Branch:** `I-1797526720-hac-ledger-order-check/P-1797526784-PIA-Q3AOM/E-1797527588-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797526720-hac-ledger-order-check/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T18:04:40.000Z`
- **Evaluated Commit SHA:** `4e37018ffdc84c2750a99343bc848d36cae0a4fa`
- **Base SHA:** `c3da91f5dc6619a4f5c2a38438719ea31b1225d7`
- **Merge-Base SHA:** `c3da91f5dc6619a4f5c2a38438719ea31b1225d7`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `2546.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `4.20`             | `0.29`            | `3.91`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `18.00`            | `18.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `18.11`            | `14.06`           | `4.05`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `18.11`            | `14.06`           | `4.05`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|4.20 - 0.29| = 3.91$
- **Impact Error:** $|18.00 - 18.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 18.0 + 0.5 \times 2.5 - 0.3 \times 4.20 - 6.00 + 8.28 = 18.11$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 18.0 + 0.5 \times 2.5 - 0.3 \times 0.29 - 5.10 = 14.06$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 18.0 + 0.5 \times 2.5 - 0.3 \times 0.29 - 5.10 = 14.06$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.05$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.8` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797526784-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 0.90$). The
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
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
