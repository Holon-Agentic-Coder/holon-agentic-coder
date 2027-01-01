# Plan Calibration Report: P-1798731239-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798731166-hac-board-reads-rest-and-events/P-1798731239-ANA-G4N.md`](P-1798731239-ANA-G4N.md)
- **Execution ID:** `E-1798731540-ANA-G4N`
- **Execution Branch:** `I-1798731166-hac-board-reads-rest-and-events/P-1798731239-ANA-G4N/E-1798731540-ANA-G4N/_`
- **Intent Branch:** `I-1798731166-hac-board-reads-rest-and-events/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-31T16:53:13.000Z`
- **Evaluated Commit SHA:** `6232c31b3040e0c5148fc0ac381c1e019f860b80`
- **Base SHA:** `12ad5bb5f55e9b8932b1d16263c02fd3fe7fa65e`
- **Merge-Base SHA:** `12ad5bb5f55e9b8932b1d16263c02fd3fe7fa65e`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `253,516`
- **Execution Duration:** `861.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.50`            | `3.00`            | `8.50`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `48.59`            | `34.45`           | `14.14`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `48.59`            | `34.45`           | `14.14`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|11.50 - 3.00| = 8.50$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 45.0 + 0.5 \times 4.5 - 0.3 \times 11.50 - 14.00 + 28.70 = 48.59$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 4.5 - 0.3 \times 3.00 - 11.90 = 34.45$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 4.5 - 0.3 \times 3.00 - 11.90 = 34.45$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -14.14$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `9.9` (12 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798731239-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 2.10$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `92.3%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/orchestration/test_watch_slots_sync.py`

---

## 6. Review Churn

- **Full reviews:** `3`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 17 changed file(s).

- Changed files checked: 17
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
