# Plan Calibration Report: P-1797213751-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797213707-hac-stage2-fast-path-v2/P-1797213751-PIA-Q3AOM.md`](P-1797213751-PIA-Q3AOM.md)
- **Execution ID:** `E-1797214182-PIA-Q3AOM`
- **Execution Branch:** `I-1797213707-hac-stage2-fast-path-v2/P-1797213751-PIA-Q3AOM/E-1797214182-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797213707-hac-stage2-fast-path-v2/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-14T03:37:12.000Z`
- **Evaluated Commit SHA:** `f2b591e4b47db2ba65b19361034e777c803061b6`
- **Base SHA:** `58e748a93775d201586722635684067b4c0c3105`
- **Merge-Base SHA:** `58e748a93775d201586722635684067b4c0c3105`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `2223.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `9.50`             | `1.14`            | `8.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `68.00`            | `68.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `22.00`            | `18.70`           | `3.30`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `59.16`            | `68.96`           | `9.80`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `59.16`            | `68.96`           | `9.80`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|9.50 - 1.14| = 8.36$
- **Impact Error:** $|68.00 - 68.00| = 0.00$
- **Cost Error:** $|22.00 - 18.70| = 3.30$
- **Learning Value Error:** $|40.00 - 40.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 68.0 + 0.5 \times 40.0 - 0.3 \times 9.50 - 22.00 + 8.25 = 59.16$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 68.0 + 0.5 \times 40.0 - 0.3 \times 1.14 - 18.70 = 68.96$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 68.0 + 0.5 \times 40.0 - 0.3 \times 1.14 - 18.70 = 68.96$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.80$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.7` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797213751-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 3.30$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
