# Plan Calibration Report: P-1797549807-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797549293-hac-broad-except-logged-b2/P-1797549807-PIA-Q3AOM.md`](P-1797549807-PIA-Q3AOM.md)
- **Execution ID:** `E-1797550642-PIA-Q3AOM`
- **Execution Branch:** `I-1797549293-hac-broad-except-logged-b2/P-1797549807-PIA-Q3AOM/E-1797550642-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797549293-hac-broad-except-logged-b2/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T00:13:56.000Z`
- **Evaluated Commit SHA:** `4eb5e6af25df888aa0dcb636b4c4456b35850cae`
- **Base SHA:** `0720c659c6b92b4c7a5989425c0221612d94ad81`
- **Merge-Base SHA:** `0720c659c6b92b4c7a5989425c0221612d94ad81`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1501.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.00`            | `1.07`            | `9.93`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `58.00`            | `58.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.60`             | `2.60`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `31.08`            | `38.58`           | `7.50`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `31.08`            | `38.58`           | `7.50`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|11.00 - 1.07| = 9.93$
- **Impact Error:** $|58.00 - 58.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|2.60 - 2.60| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 58.0 + 0.5 \times 2.6 - 0.3 \times 11.00 - 24.00 + 7.20 = 31.08$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 58.0 + 0.5 \times 2.6 - 0.3 \times 1.07 - 20.40 = 38.58$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 58.0 + 0.5 \times 2.6 - 0.3 \times 1.07 - 20.40 = 38.58$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.50$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.4` (9 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797549807-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 3.60$). The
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
comment(s) across 14 changed file(s).

- Changed files checked: 14
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
