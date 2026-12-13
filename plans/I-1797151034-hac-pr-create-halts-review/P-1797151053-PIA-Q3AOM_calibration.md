# Plan Calibration Report: P-1797151053-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797151034-hac-pr-create-halts-review/P-1797151053-PIA-Q3AOM.md`](P-1797151053-PIA-Q3AOM.md)
- **Execution ID:** `E-1797151325-PIA-Q3AOM`
- **Execution Branch:** `I-1797151034-hac-pr-create-halts-review/P-1797151053-PIA-Q3AOM/E-1797151325-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797151034-hac-pr-create-halts-review/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-13T09:46:25.000Z`
- **Evaluated Commit SHA:** `1001cf6dc315e1fc62aec3307b4615eb337209d4`
- **Base SHA:** `9de7cfa8f9a62b6c3f103e372cdbd02c2fbe0edf`
- **Merge-Base SHA:** `9de7cfa8f9a62b6c3f103e372cdbd02c2fbe0edf`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `2010.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `5.80`             | `0.69`            | `5.11`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `38.00`            | `38.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `1.80`             | `1.53`            | `0.27`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `44.63`            | `37.51`           | `7.12`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `44.63`            | `37.51`           | `7.12`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|5.80 - 0.69| = 5.11$
- **Impact Error:** $|38.00 - 38.00| = 0.00$
- **Cost Error:** $|1.80 - 1.53| = 0.27$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 38.0 + 0.5 \times 2.5 - 0.3 \times 5.80 - 1.80 + 14.62 = 44.63$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 38.0 + 0.5 \times 2.5 - 0.3 \times 0.69 - 1.53 = 37.51$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 38.0 + 0.5 \times 2.5 - 0.3 \times 0.69 - 1.53 = 37.51$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -7.12$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.2` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797151053-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 0.27$). The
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
