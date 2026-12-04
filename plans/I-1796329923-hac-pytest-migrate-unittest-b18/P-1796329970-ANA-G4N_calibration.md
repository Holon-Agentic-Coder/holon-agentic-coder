# Plan Calibration Report: P-1796329970-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796329923-hac-pytest-migrate-unittest-b18/P-1796329970-ANA-G4N.md`](P-1796329970-ANA-G4N.md)
- **Execution ID:** `E-1796330317-ANA-G4N`
- **Execution Branch:** `I-1796329923-hac-pytest-migrate-unittest-b18/P-1796329970-ANA-G4N/E-1796330317-ANA-G4N/_`
- **Intent Branch:** `I-1796329923-hac-pytest-migrate-unittest-b18/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T23:14:59.000Z`
- **Evaluated Commit SHA:** `433f22b44a1c7d62ff809dd35c601bb9ef34ed79`
- **Base SHA:** `063d0f67dca877d5588ebf1766a39824c7f1c814`
- **Merge-Base SHA:** `063d0f67dca877d5588ebf1766a39824c7f1c814`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `063d0f67dca877d5588ebf1766a39824c7f1c814` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.50`             | `3.04`            | `3.46`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `39.85`            | `51.69`           | `11.84`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `39.85`            | `51.69`           | `11.84`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|6.50 - 3.04| = 3.46$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 72.0 + 0.5 \times 2.0 - 0.3 \times 6.50 - 24.00 = 39.85$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 2.0 - 0.3 \times 3.04 - 20.40 = 51.69$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 2.0 - 0.3 \times 3.04 - 20.40 = 51.69$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +11.84$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796329970-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 3.60$). The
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

- **Full reviews:** `4`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `3`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `3`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 2 docstring(s) and removed 3
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 2
- Removed comments (not '# why:'): 3
