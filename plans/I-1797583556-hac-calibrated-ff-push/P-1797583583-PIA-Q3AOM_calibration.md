# Plan Calibration Report: P-1797583583-PIA-Q3AOM

- **Plan Reference:** [`plans/I-1797583556-hac-calibrated-ff-push/P-1797583583-PIA-Q3AOM.md`](P-1797583583-PIA-Q3AOM.md)
- **Execution ID:** `E-1797583770-PIA-Q3AOM`
- **Execution Branch:** `I-1797583556-hac-calibrated-ff-push/P-1797583583-PIA-Q3AOM/E-1797583770-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797583556-hac-calibrated-ff-push/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T09:25:02.000Z`
- **Evaluated Commit SHA:** `3357b1c590ef627d68c61fa8305a9f0c952ba2b0`
- **Base SHA:** `67a7273ed529c332ab3bcba0922c7ca6a278c5ac`
- **Merge-Base SHA:** `67a7273ed529c332ab3bcba0922c7ca6a278c5ac`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `760.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.00`             | `0.32`            | `4.68`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `41.30`            | `44.25`           | `2.95`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `41.30`            | `44.25`           | `2.95`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|5.00 - 0.32| = 4.68$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 55.0 + 0.5 \times 2.5 - 0.3 \times 5.00 - 14.00 + 6.05 = 41.30$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 2.5 - 0.3 \times 0.32 - 11.90 = 44.25$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 2.5 - 0.3 \times 0.32 - 11.90 = 44.25$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.95$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797583583-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 2.10$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `40.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/flow/test_calibrate_sync_refs.py`
- `apps/sandbox-executor/tests/test_calibrate_rebuild.py`
- `apps/sandbox-executor/tests/test_calibrate_sync.py`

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
