# Plan Calibration Report: P-1796327674-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796327648-hac-pytest-migrate-unittest-b15/P-1796327674-ANA-G4N.md`](P-1796327674-ANA-G4N.md)
- **Execution ID:** `E-1796327959-ANA-G4N`
- **Execution Branch:** `I-1796327648-hac-pytest-migrate-unittest-b15/P-1796327674-ANA-G4N/E-1796327959-ANA-G4N/_`
- **Intent Branch:** `I-1796327648-hac-pytest-migrate-unittest-b15/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T22:14:36.000Z`
- **Evaluated Commit SHA:** `0582d1ead063facc863b8092fccc9d48ea3394e1`
- **Base SHA:** `37380da37f6f26cf9a971ee4e8712f7029150d89`
- **Merge-Base SHA:** `37380da37f6f26cf9a971ee4e8712f7029150d89`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `37380da37f6f26cf9a971ee4e8712f7029150d89` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.20`             | `3.04`            | `5.16`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `57.00`            | `57.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.50`            | `12.32`           | `2.18`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `33.81`            | `45.52`           | `11.71`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `33.81`            | `45.52`           | `11.71`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|8.20 - 3.04| = 5.16$
- **Impact Error:** $|57.00 - 57.00| = 0.00$
- **Cost Error:** $|14.50 - 12.32| = 2.18$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 57.0 + 0.5 \times 3.5 - 0.3 \times 8.20 - 14.50 = 33.81$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 57.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 12.32 = 45.52$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 57.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 12.32 = 45.52$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +11.71$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796327674-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.18$). The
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

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 23 docstring(s) and removed
47 comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 23
- Removed comments (not '# why:'): 47
