# Plan Calibration Report: P-1797782275-ANA-G4N

- **Plan Reference:** [`plans/I-1797775797-hac-stage4-sync-moved-base/P-1797782275-ANA-G4N.md`](P-1797782275-ANA-G4N.md)
- **Execution ID:** `E-1797782538-ANA-G4N`
- **Execution Branch:** `I-1797775797-hac-stage4-sync-moved-base/P-1797782275-ANA-G4N/E-1797782538-ANA-G4N/_`
- **Intent Branch:** `I-1797775797-hac-stage4-sync-moved-base/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T16:43:43.000Z`
- **Evaluated Commit SHA:** `eb86d776636b5361bf78a4c10334c2ec79d32a04`
- **Base SHA:** `1829a137305d7838a78220e335d5a720dd6b2b20`
- **Merge-Base SHA:** `1829a137305d7838a78220e335d5a720dd6b2b20`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `183,720`
- **Execution Duration:** `1840.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.83`             | `1.00`            | `0.17`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `3.40`             | `0.51`            | `2.89`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `48.00`            | `48.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.50`             | `5.52`            | `0.98`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `44.92`            | `44.33`           | `0.59`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `44.92`            | `44.33`           | `0.59`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.83 - 1.00| = 0.17$
- **Entropy Error:** $|3.40 - 0.51| = 2.89$
- **Impact Error:** $|48.00 - 48.00| = 0.00$
- **Cost Error:** $|6.50 - 5.52| = 0.98$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.83 \times 48.0 + 0.5 \times 4.0 - 0.3 \times 3.40 - 6.50 + 10.60 = 44.92$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 48.0 + 0.5 \times 4.0 - 0.3 \times 0.51 - 5.52 = 44.33$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 48.0 + 0.5 \times 4.0 - 0.3 \times 0.51 - 5.52 = 44.33$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.59$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797782275-ANA-G4N` executed with minimal error ($p\_success\_error = 0.17$, $cost\_error = 0.98$). The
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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
