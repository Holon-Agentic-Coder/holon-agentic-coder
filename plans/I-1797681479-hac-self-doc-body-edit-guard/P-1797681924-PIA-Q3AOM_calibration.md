# Plan Calibration Report: P-1797681924-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797681479-hac-self-doc-body-edit-guard/P-1797681924-PIA-Q3AOM.md`](P-1797681924-PIA-Q3AOM.md)
- **Execution ID:** `E-1797682529-PIA-Q3AOM`
- **Execution Branch:** `I-1797681479-hac-self-doc-body-edit-guard/P-1797681924-PIA-Q3AOM/E-1797682529-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797681479-hac-self-doc-body-edit-guard/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T13:24:25.000Z`
- **Evaluated Commit SHA:** `46b4bb1ccf55ca5737d32bed3273341eeda9bf19`
- **Base SHA:** `e1247015c7cfaa1032d4cf23a01520593e72734b`
- **Merge-Base SHA:** `e1247015c7cfaa1032d4cf23a01520593e72734b`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1316.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `3.50`             | `0.30`            | `3.20`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `5.00`             | `4.25`            | `0.75`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `43.68`            | `37.16`           | `6.52`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `43.68`            | `37.16`           | `6.52`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|3.50 - 0.30| = 3.20$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|5.00 - 4.25| = 0.75$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 40.0 + 0.5 \times 3.0 - 0.3 \times 3.50 - 5.00 + 12.23 = 43.68$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 3.0 - 0.3 \times 0.30 - 4.25 = 37.16$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 3.0 - 0.3 \times 0.30 - 4.25 = 37.16$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.52$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797681924-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 0.75$). The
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
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
