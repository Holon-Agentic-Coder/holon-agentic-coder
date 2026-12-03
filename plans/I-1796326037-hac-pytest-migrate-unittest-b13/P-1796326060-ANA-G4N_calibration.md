# Plan Calibration Report: P-1796326060-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796326037-hac-pytest-migrate-unittest-b13/P-1796326060-ANA-G4N.md`](P-1796326060-ANA-G4N.md)
- **Execution ID:** `E-1796326350-ANA-G4N`
- **Execution Branch:** `I-1796326037-hac-pytest-migrate-unittest-b13/P-1796326060-ANA-G4N/E-1796326350-ANA-G4N/_`
- **Intent Branch:** `I-1796326037-hac-pytest-migrate-unittest-b13/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T22:14:08.000Z`
- **Evaluated Commit SHA:** `3c7879580c38be9086ee327a789b69d5dec54c9d`
- **Base SHA:** `37380da37f6f26cf9a971ee4e8712f7029150d89`
- **Merge-Base SHA:** `37380da37f6f26cf9a971ee4e8712f7029150d89`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `37380da37f6f26cf9a971ee4e8712f7029150d89` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.70`             | `3.04`            | `3.66`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `42.00`            | `42.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `22.70`            | `30.94`           | `8.24`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `22.70`            | `30.94`           | `8.24`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|6.70 - 3.04| = 3.66$
- **Impact Error:** $|42.00 - 42.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 42.0 + 0.5 \times 3.5 - 0.3 \times 6.70 - 14.00 = 22.70$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 42.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 11.90 = 30.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 42.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 11.90 = 30.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.24$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796326060-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 2.10$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `2`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `2`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 9 docstring(s) and removed 39
comment(s) across 15 changed file(s).

- Changed files checked: 15
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 9
- Removed comments (not '# why:'): 39
