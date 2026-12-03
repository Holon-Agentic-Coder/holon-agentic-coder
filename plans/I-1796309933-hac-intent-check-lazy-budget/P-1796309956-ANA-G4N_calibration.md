# Plan Calibration Report: P-1796309956-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796309933-hac-intent-check-lazy-budget/P-1796309956-ANA-G4N.md`](P-1796309956-ANA-G4N.md)
- **Execution ID:** `E-1796310167-ANA-G4N`
- **Execution Branch:** `I-1796309933-hac-intent-check-lazy-budget/P-1796309956-ANA-G4N/E-1796310167-ANA-G4N/_`
- **Intent Branch:** `I-1796309933-hac-intent-check-lazy-budget/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T19:11:10.000Z`
- **Evaluated Commit SHA:** `4d6f707b0fd39038aa5a858b5de8efb8a8083ef5`
- **Base SHA:** `a2db73ae53cf9928acb3b4269197cc306173b45a`
- **Merge-Base SHA:** `a2db73ae53cf9928acb3b4269197cc306173b45a`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `a2db73ae53cf9928acb3b4269197cc306173b45a` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.20`             | `0.77`            | `3.43`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `51.51`            | `67.12`           | `15.61`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `51.51`            | `67.12`           | `15.61`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|4.20 - 0.77| = 3.43$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 78.0 + 0.5 \times 2.5 - 0.3 \times 4.20 - 14.00 = 51.51$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 2.5 - 0.3 \times 0.77 - 11.90 = 67.12$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 2.5 - 0.3 \times 0.77 - 11.90 = 67.12$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +15.61$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.4` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796309956-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 2.10$). The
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
- **Pipeline runs:** `3`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
