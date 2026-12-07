# Plan Calibration Report: P-1796634352-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796634317-hac-redaction-docker-mount-path/P-1796634352-ANA-G4N.md`](P-1796634352-ANA-G4N.md)
- **Execution ID:** `E-1796634644-ANA-G4N`
- **Execution Branch:** `I-1796634317-hac-redaction-docker-mount-path/P-1796634352-ANA-G4N/E-1796634644-ANA-G4N/_`
- **Intent Branch:** `I-1796634317-hac-redaction-docker-mount-path/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T09:44:42.000Z`
- **Evaluated Commit SHA:** `9fbb2fd1791a6e70599a76887fd6fc62b1b73be5`
- **Base SHA:** `89b98e75ad5bc6004261ca4cd1ee9021894de4a4`
- **Merge-Base SHA:** `89b98e75ad5bc6004261ca4cd1ee9021894de4a4`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `86,023`
- **Execution Duration:** `856.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.96`             | `0.24`            | `1.72`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `55.68`            | `51.83`           | `3.85`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `55.68`            | `51.83`           | `3.85`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|1.96 - 0.24| = 1.72$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 1.96 - 6.00 + 11.87 = 55.68$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 0.24 - 5.10 = 51.83$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 0.24 - 5.10 = 51.83$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -3.85$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.7` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796634352-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 0.90$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
