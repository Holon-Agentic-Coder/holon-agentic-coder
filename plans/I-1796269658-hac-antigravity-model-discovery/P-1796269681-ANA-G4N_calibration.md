# Plan Calibration Report: P-1796269681-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796269658-hac-antigravity-model-discovery/P-1796269681-ANA-G4N.md`](P-1796269681-ANA-G4N.md)
- **Execution ID:** `E-1796269961-ANA-G4N`
- **Execution Branch:** `I-1796269658-hac-antigravity-model-discovery/P-1796269681-ANA-G4N/E-1796269961-ANA-G4N/_`
- **Intent Branch:** `I-1796269658-hac-antigravity-model-discovery/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T12:34:30.000Z`
- **Evaluated Commit SHA:** `d74cba2a9c159854d89822cc0f44f37156f89ead`
- **Base SHA:** `3fdece020de128c8a8620395ccb4bc1b5bc758a5`
- **Merge-Base SHA:** `3fdece020de128c8a8620395ccb4bc1b5bc758a5`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `3fdece020de128c8a8620395ccb4bc1b5bc758a5` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.99`             | `1.10`            | `4.89`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.20`            | `74.52`           | `16.32`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `58.20`            | `74.52`           | `16.32`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|5.99 - 1.10| = 4.89$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 5.99 - 14.00 = 58.20$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 1.10 - 11.90 = 74.52$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 1.10 - 11.90 = 74.52$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +16.32$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.5` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796269681-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.10$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `85.7%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/runners/__init__.py`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `3`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 2
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 2
