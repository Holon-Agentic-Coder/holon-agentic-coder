# Plan Calibration Report: P-1796266301-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796266274-hac-review-loop-verdict-core/P-1796266301-ANA-G4N.md`](P-1796266301-ANA-G4N.md)
- **Execution ID:** `E-1796266755-ANA-G4N`
- **Execution Branch:** `I-1796266274-hac-review-loop-verdict-core/P-1796266301-ANA-G4N/E-1796266755-ANA-G4N/_`
- **Intent Branch:** `I-1796266274-hac-review-loop-verdict-core/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T04:06:44.000Z`
- **Evaluated Commit SHA:** `3c733869aa1065750e0e5a7f929a01e3fb1273ef`
- **Base SHA:** `542ff14a8c6a245d68890e0718c39a23317bf3a4`
- **Merge-Base SHA:** `542ff14a8c6a245d68890e0718c39a23317bf3a4`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `542ff14a8c6a245d68890e0718c39a23317bf3a4` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.54`             | `3.04`            | `4.50`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.50`            | `13.17`           | `2.33`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `53.69`            | `69.67`           | `15.98`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `53.69`            | `69.67`           | `15.98`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|7.54 - 3.04| = 4.50$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|15.50 - 13.17| = 2.33$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 82.0 + 0.5 \times 3.5 - 0.3 \times 7.54 - 15.50 = 53.69$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 13.17 = 69.67$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 13.17 = 69.67$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +15.98$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796266301-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.33$). The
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
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 50
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 50
