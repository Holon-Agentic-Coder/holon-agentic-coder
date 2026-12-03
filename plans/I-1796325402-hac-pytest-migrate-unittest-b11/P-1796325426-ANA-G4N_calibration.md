# Plan Calibration Report: P-1796325426-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796325402-hac-pytest-migrate-unittest-b11/P-1796325426-ANA-G4N.md`](P-1796325426-ANA-G4N.md)
- **Execution ID:** `E-1796325685-ANA-G4N`
- **Execution Branch:** `I-1796325402-hac-pytest-migrate-unittest-b11/P-1796325426-ANA-G4N/E-1796325685-ANA-G4N/_`
- **Intent Branch:** `I-1796325402-hac-pytest-migrate-unittest-b11/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T22:24:12.000Z`
- **Evaluated Commit SHA:** `df0ad1e3b8187c7953672646d9a415fdc9a14cc2`
- **Base SHA:** `37380da37f6f26cf9a971ee4e8712f7029150d89`
- **Merge-Base SHA:** `37380da37f6f26cf9a971ee4e8712f7029150d89`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `37380da37f6f26cf9a971ee4e8712f7029150d89` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.64`             | `1.54`            | `2.10`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `11.50`            | `9.78`            | `1.72`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `28.66`            | `35.51`           | `6.85`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `28.66`            | `35.51`           | `6.85`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|3.64 - 1.54| = 2.10$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|11.50 - 9.78| = 1.72$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 3.64 - 11.50 = 28.66$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 1.54 - 9.78 = 35.51$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 1.54 - 9.78 = 35.51$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +6.85$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.0` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796325426-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.72$). The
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
- **Approval carry-overs:** `1`
- **Pipeline runs:** `0`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 16 changed file(s).

- Changed files checked: 16
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
