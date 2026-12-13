# Plan Calibration Report: P-1797192282-PIA-Q3AOM

- **Plan Reference:** [`plans/I-1797192184-hac-flow-init-no-logic/P-1797192282-PIA-Q3AOM.md`](P-1797192282-PIA-Q3AOM.md)
- **Execution ID:** `E-1797193413-PIA-Q3AOM`
- **Execution Branch:** `I-1797192184-hac-flow-init-no-logic/P-1797192282-PIA-Q3AOM/E-1797193413-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797192184-hac-flow-init-no-logic/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-13T20:57:23.000Z`
- **Evaluated Commit SHA:** `b8046bafa0f023394acc08ec2860a8f2150dd67f`
- **Base SHA:** `3ee5efcfdcdc8f330fa220a1116d89dc4088b19c`
- **Merge-Base SHA:** `3ee5efcfdcdc8f330fa220a1116d89dc4088b19c`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1151.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `4.40`             | `0.44`            | `3.96`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `27.00`            | `27.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `2.00`             | `1.70`            | `0.30`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `38.14`            | `27.17`           | `10.97`                               | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `38.14`            | `27.17`           | `10.97`                               | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|4.40 - 0.44| = 3.96$
- **Impact Error:** $|27.00 - 27.00| = 0.00$
- **Cost Error:** $|2.00 - 1.70| = 0.30$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 27.0 + 0.5 \times 4.0 - 0.3 \times 4.40 - 2.00 + 14.62 = 38.14$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 27.0 + 0.5 \times 4.0 - 0.3 \times 0.44 - 1.70 = 27.17$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 27.0 + 0.5 \times 4.0 - 0.3 \times 0.44 - 1.70 = 27.17$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -10.97$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.3` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797192282-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 0.30$). The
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
- **Review iterations:** `1` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
