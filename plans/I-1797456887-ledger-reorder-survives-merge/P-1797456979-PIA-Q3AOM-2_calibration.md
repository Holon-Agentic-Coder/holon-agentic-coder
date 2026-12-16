# Plan Calibration Report: P-1797456979-PIA-Q3AOM-2

- **Plan Reference:**
  [`plans/I-1797456887-ledger-reorder-survives-merge/P-1797456979-PIA-Q3AOM-2.md`](P-1797456979-PIA-Q3AOM-2.md)
- **Execution ID:** `E-1797457859-PIA-Q3AOM`
- **Execution Branch:** `I-1797456887-ledger-reorder-survives-merge/P-1797456979-PIA-Q3AOM-2/E-1797457859-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797456887-ledger-reorder-survives-merge/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-16T22:53:41.000Z`
- **Evaluated Commit SHA:** `7dd4a9e008d88a676fa78d93db6a0ea9f7ba9c94`
- **Base SHA:** `d8464d1ac8c5a6ef73e1ce65f25a9edf485da3fd`
- **Merge-Base SHA:** `d8464d1ac8c5a6ef73e1ce65f25a9edf485da3fd`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1969.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.65`             | `1.00`            | `0.35`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.00`            | `0.82`            | `10.18`                               | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.50`            | `12.32`           | `2.18`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `32.13`            | `51.18`           | `19.05`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `32.13`            | `51.18`           | `19.05`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.65 - 1.00| = 0.35$
- **Entropy Error:** $|11.00 - 0.82| = 10.18$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|14.50 - 12.32| = 2.18$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.65 \times 62.0 + 0.5 \times 3.5 - 0.3 \times 11.00 - 14.50 + 7.88 = 32.13$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 3.5 - 0.3 \times 0.82 - 12.32 = 51.18$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 3.5 - 0.3 \times 0.82 - 12.32 = 51.18$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +19.05$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.6` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797456979-PIA-Q3AOM-2` executed with minimal error ($p\_success\_error = 0.35$, $cost\_error = 2.18$). The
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
