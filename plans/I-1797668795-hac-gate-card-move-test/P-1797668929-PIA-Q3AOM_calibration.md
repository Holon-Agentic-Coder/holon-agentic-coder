# Plan Calibration Report: P-1797668929-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797668795-hac-gate-card-move-test/P-1797668929-PIA-Q3AOM.md`](P-1797668929-PIA-Q3AOM.md)
- **Execution ID:** `E-1797669338-PIA-Q3AOM`
- **Execution Branch:** `I-1797668795-hac-gate-card-move-test/P-1797668929-PIA-Q3AOM/E-1797669338-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797668795-hac-gate-card-move-test/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T09:06:14.000Z`
- **Evaluated Commit SHA:** `7b8fa083cd5063339f29218318d259e8e18218fb`
- **Base SHA:** `1e85aa4391ab905cca49ebb833fc569549ac8554`
- **Merge-Base SHA:** `1e85aa4391ab905cca49ebb833fc569549ac8554`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1319.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.00`             | `0.23`            | `6.77`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `32.16`            | `29.18`           | `2.98`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `32.16`            | `29.18`           | `2.98`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|7.00 - 0.23| = 6.77$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 40.0 + 0.5 \times 4.0 - 0.3 \times 7.00 - 15.00 + 13.26 = 32.16$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 4.0 - 0.3 \times 0.23 - 12.75 = 29.18$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 4.0 - 0.3 \times 0.23 - 12.75 = 29.18$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.98$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.6` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797668929-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.25$). The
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
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
