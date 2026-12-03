# Plan Calibration Report: P-1796329270-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796329243-hac-pytest-migrate-unittest-b17/P-1796329270-ANA-G4N.md`](P-1796329270-ANA-G4N.md)
- **Execution ID:** `E-1796329532-ANA-G4N`
- **Execution Branch:** `I-1796329243-hac-pytest-migrate-unittest-b17/P-1796329270-ANA-G4N/E-1796329532-ANA-G4N/_`
- **Intent Branch:** `I-1796329243-hac-pytest-migrate-unittest-b17/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T22:16:21.000Z`
- **Evaluated Commit SHA:** `3c9e90a765dd7f1d9b2d94c8f53e8dde3fbf60ff`
- **Base SHA:** `37380da37f6f26cf9a971ee4e8712f7029150d89`
- **Merge-Base SHA:** `37380da37f6f26cf9a971ee4e8712f7029150d89`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `37380da37f6f26cf9a971ee4e8712f7029150d89` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.02`             | `3.04`            | `0.98`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `65.00`            | `65.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.50`            | `8.92`            | `1.58`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `44.14`            | `56.42`           | `12.28`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `44.14`            | `56.42`           | `12.28`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|4.02 - 3.04| = 0.98$
- **Impact Error:** $|65.00 - 65.00| = 0.00$
- **Cost Error:** $|10.50 - 8.92| = 1.58$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 65.0 + 0.5 \times 2.5 - 0.3 \times 4.02 - 10.50 = 44.14$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 65.0 + 0.5 \times 2.5 - 0.3 \times 3.04 - 8.92 = 56.42$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 65.0 + 0.5 \times 2.5 - 0.3 \times 3.04 - 8.92 = 56.42$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +12.28$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796329270-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 1.58$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 9 docstring(s) and removed 4
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 9
- Removed comments (not '# why:'): 4
