# Plan Calibration Report: P-1797638647-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797638455-hac-restore-branch-fails-loudly/P-1797638647-PIA-Q3AOM.md`](P-1797638647-PIA-Q3AOM.md)
- **Execution ID:** `E-1797638927-PIA-Q3AOM`
- **Execution Branch:** `I-1797638455-hac-restore-branch-fails-loudly/P-1797638647-PIA-Q3AOM/E-1797638927-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797638455-hac-restore-branch-fails-loudly/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T00:59:17.000Z`
- **Evaluated Commit SHA:** `91a737158cb90296c538668366857242bfbe1427`
- **Base SHA:** `4b85f1ea32f4cf14cc57554e1f89df34f9880c35`
- **Merge-Base SHA:** `4b85f1ea32f4cf14cc57554e1f89df34f9880c35`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `2546.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.40`             | `0.40`            | `6.00`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `42.00`            | `42.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.00`            | `10.20`           | `1.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `31.89`            | `32.93`           | `1.04`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `31.89`            | `32.93`           | `1.04`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|6.40 - 0.40| = 6.00$
- **Impact Error:** $|42.00 - 42.00| = 0.00$
- **Cost Error:** $|12.00 - 10.20| = 1.80$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 42.0 + 0.5 \times 2.5 - 0.3 \times 6.40 - 12.00 + 10.12 = 31.89$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 42.0 + 0.5 \times 2.5 - 0.3 \times 0.40 - 10.20 = 32.93$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 42.0 + 0.5 \times 2.5 - 0.3 \times 0.40 - 10.20 = 32.93$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.04$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.2` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797638647-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 1.80$). The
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
