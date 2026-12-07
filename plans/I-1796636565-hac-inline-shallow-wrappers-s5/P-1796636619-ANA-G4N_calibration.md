# Plan Calibration Report: P-1796636619-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796636565-hac-inline-shallow-wrappers-s5/P-1796636619-ANA-G4N.md`](P-1796636619-ANA-G4N.md)
- **Execution ID:** `E-1796638974-ANA-G4N`
- **Execution Branch:** `I-1796636565-hac-inline-shallow-wrappers-s5/P-1796636619-ANA-G4N/E-1796638974-ANA-G4N/_`
- **Intent Branch:** `I-1796636565-hac-inline-shallow-wrappers-s5/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T11:13:36.000Z`
- **Evaluated Commit SHA:** `a262d746fa309f4146b848506abcd13ffacbbc19`
- **Base SHA:** `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b`
- **Merge-Base SHA:** `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b` with the target
  branch)
- **Actual Tokens:** `129,955`
- **Execution Duration:** `1151.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.93`             | `1.00`            | `0.07`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.70`             | `0.52`            | `1.18`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `5.50`             | `4.67`            | `0.83`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `53.36`            | `46.17`           | `7.19`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `53.36`            | `46.17`           | `7.19`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.93 - 1.00| = 0.07$
- **Entropy Error:** $|1.70 - 0.52| = 1.18$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|5.50 - 4.67| = 0.83$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.93 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 1.70 - 5.50 + 11.87 = 53.36$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 0.52 - 4.67 = 46.17$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 0.52 - 4.67 = 46.17$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -7.19$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796636619-ANA-G4N` executed with minimal error ($p\_success\_error = 0.07$, $cost\_error = 0.83$). The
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

- **Full reviews:** `2`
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
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
