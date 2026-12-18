# Plan Calibration Report: P-1797549835-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797549214-hac-checkpoint-bounded-logs/P-1797549835-PIA-Q3AOM.md`](P-1797549835-PIA-Q3AOM.md)
- **Execution ID:** `E-1797550475-PIA-Q3AOM`
- **Execution Branch:** `I-1797549214-hac-checkpoint-bounded-logs/P-1797549835-PIA-Q3AOM/E-1797550475-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797549214-hac-checkpoint-bounded-logs/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T00:26:44.000Z`
- **Evaluated Commit SHA:** `398f926d834a70f57e502a7a0abcc7c6182e1b94`
- **Base SHA:** `0631d5ea07516703032b2e70f9ebc7ad8025ab6c`
- **Merge-Base SHA:** `0631d5ea07516703032b2e70f9ebc7ad8025ab6c`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1675.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.40`             | `0.46`            | `4.94`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `26.00`            | `22.10`           | `3.90`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.20`             | `4.20`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `32.52`            | `41.86`           | `9.34`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `32.52`            | `41.86`           | `9.34`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|5.40 - 0.46| = 4.94$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|26.00 - 22.10| = 3.90$
- **Learning Value Error:** $|4.20 - 4.20| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 62.0 + 0.5 \times 4.2 - 0.3 \times 5.40 - 26.00 + 7.20 = 32.52$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 4.2 - 0.3 \times 0.46 - 22.10 = 41.86$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 4.2 - 0.3 \times 0.46 - 22.10 = 41.86$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.34$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.4` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797549835-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 3.90$). The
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
