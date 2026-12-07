# Plan Calibration Report: P-1796628337-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1796628310-hac-calibration-token-report/P-1796628337-ANA-G4N-2.md`](P-1796628337-ANA-G4N-2.md)
- **Execution ID:** `E-1796628569-ANA-G4N`
- **Execution Branch:** `I-1796628310-hac-calibration-token-report/P-1796628337-ANA-G4N-2/E-1796628569-ANA-G4N/_`
- **Intent Branch:** `I-1796628310-hac-calibration-token-report/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T07:52:27.000Z`
- **Evaluated Commit SHA:** `c0529b3563576fcb470c5be0b4b173fb26ae88e2`
- **Base SHA:** `8cc7640ddca121d861b0b841ec23db094b245fa7`
- **Merge-Base SHA:** `8cc7640ddca121d861b0b841ec23db094b245fa7`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.93`             | `1.00`            | `0.07`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.20`             | `0.26`            | `0.94`                                | High (≤ 1.0)    | Overestimated Risk      |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `5.50`             | `4.67`            | `0.83`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `53.26`            | `46.00`           | `7.26`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `53.26`            | `46.00`           | `7.26`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.93 - 1.00| = 0.07$
- **Entropy Error:** $|1.20 - 0.26| = 0.94$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|5.50 - 4.67| = 0.83$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.93 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 1.20 - 5.50 + 11.87 = 53.26$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 0.26 - 4.67 = 46.00$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 0.26 - 4.67 = 46.00$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -7.26$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.7` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796628337-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.07$, $cost\_error = 0.83$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
