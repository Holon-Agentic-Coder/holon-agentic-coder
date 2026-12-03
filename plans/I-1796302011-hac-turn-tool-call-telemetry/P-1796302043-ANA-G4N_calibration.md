# Plan Calibration Report: P-1796302043-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796302011-hac-turn-tool-call-telemetry/P-1796302043-ANA-G4N.md`](P-1796302043-ANA-G4N.md)
- **Execution ID:** `E-1796302337-ANA-G4N`
- **Execution Branch:** `I-1796302011-hac-turn-tool-call-telemetry/P-1796302043-ANA-G4N/E-1796302337-ANA-G4N/_`
- **Intent Branch:** `I-1796302011-hac-turn-tool-call-telemetry/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T17:54:30.000Z`
- **Evaluated Commit SHA:** `68cd45ba80404fcf670ba7bbf149722469026935`
- **Base SHA:** `a2db73ae53cf9928acb3b4269197cc306173b45a`
- **Merge-Base SHA:** `a2db73ae53cf9928acb3b4269197cc306173b45a`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `a2db73ae53cf9928acb3b4269197cc306173b45a` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.80`             | `1.43`            | `2.37`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `74.00`            | `74.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.50`             | `8.07`            | `1.43`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `52.54`            | `68.00`           | `15.46`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `52.54`            | `68.00`           | `15.46`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|3.80 - 1.43| = 2.37$
- **Impact Error:** $|74.00 - 74.00| = 0.00$
- **Cost Error:** $|9.50 - 8.07| = 1.43$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 74.0 + 0.5 \times 5.0 - 0.3 \times 3.80 - 9.50 = 52.54$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 74.0 + 0.5 \times 5.0 - 0.3 \times 1.43 - 8.07 = 68.00$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 74.0 + 0.5 \times 5.0 - 0.3 \times 1.43 - 8.07 = 68.00$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +15.46$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.6` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796302043-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 1.43$). The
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

- **Full reviews:** `7`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `5`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
