# Plan Calibration Report: P-1797612241-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797612085-hac-resolver-turn-duration/P-1797612241-PIA-Q3AOM.md`](P-1797612241-PIA-Q3AOM.md)
- **Execution ID:** `E-1797612589-PIA-Q3AOM`
- **Execution Branch:** `I-1797612085-hac-resolver-turn-duration/P-1797612241-PIA-Q3AOM/E-1797612589-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797612085-hac-resolver-turn-duration/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T17:26:37.000Z`
- **Evaluated Commit SHA:** `50de2baf1a9b8beec88bccd92a1c41f3317dd74a`
- **Base SHA:** `5f2d5a17212e5c9176c5d601f9eb52ed0e371c31`
- **Merge-Base SHA:** `5f2d5a17212e5c9176c5d601f9eb52ed0e371c31`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `5f2d5a17212e5c9176c5d601f9eb52ed0e371c31` with the target
  branch)
- **Execution Duration:** `1491.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.40`             | `0.44`            | `2.96`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `38.00`            | `38.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `11.00`            | `9.35`            | `1.65`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `32.34`            | `29.52`           | `2.82`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `32.34`            | `29.52`           | `2.82`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|3.40 - 0.44| = 2.96$
- **Impact Error:** $|38.00 - 38.00| = 0.00$
- **Cost Error:** $|11.00 - 9.35| = 1.65$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 38.0 + 0.5 \times 2.0 - 0.3 \times 3.40 - 11.00 + 9.16 = 32.34$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 38.0 + 0.5 \times 2.0 - 0.3 \times 0.44 - 9.35 = 29.52$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 38.0 + 0.5 \times 2.0 - 0.3 \times 0.44 - 9.35 = 29.52$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.82$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.3` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797612241-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.65$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
