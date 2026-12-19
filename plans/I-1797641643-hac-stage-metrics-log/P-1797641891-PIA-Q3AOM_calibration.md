# Plan Calibration Report: P-1797641891-PIA-Q3AOM

- **Plan Reference:** [`plans/I-1797641643-hac-stage-metrics-log/P-1797641891-PIA-Q3AOM.md`](P-1797641891-PIA-Q3AOM.md)
- **Execution ID:** `E-1797642565-PIA-Q3AOM`
- **Execution Branch:** `I-1797641643-hac-stage-metrics-log/P-1797641891-PIA-Q3AOM/E-1797642565-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797641643-hac-stage-metrics-log/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T01:54:41.000Z`
- **Evaluated Commit SHA:** `e14be1d249d00608da25beab20ac3c2e7caf661e`
- **Base SHA:** `4d5c086c5dd81e7886af1e13205ee6c94c666098`
- **Merge-Base SHA:** `4d5c086c5dd81e7886af1e13205ee6c94c666098`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1080.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.50`             | `0.62`            | `3.88`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.00`            | `8.50`            | `1.50`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `38.52`            | `37.81`           | `0.71`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `38.52`            | `37.81`           | `0.71`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|4.50 - 0.62| = 3.88$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|10.00 - 8.50| = 1.50$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 45.0 + 0.5 \times 3.0 - 0.3 \times 4.50 - 10.00 + 10.12 = 38.52$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 3.0 - 0.3 \times 0.62 - 8.50 = 37.81$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 3.0 - 0.3 \times 0.62 - 8.50 = 37.81$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.71$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797641891-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.50$). The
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
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
