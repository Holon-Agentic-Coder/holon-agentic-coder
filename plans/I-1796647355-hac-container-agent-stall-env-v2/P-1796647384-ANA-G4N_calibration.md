# Plan Calibration Report: P-1796647384-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796647355-hac-container-agent-stall-env-v2/P-1796647384-ANA-G4N.md`](P-1796647384-ANA-G4N.md)
- **Execution ID:** `E-1796647651-ANA-G4N`
- **Execution Branch:** `I-1796647355-hac-container-agent-stall-env-v2/P-1796647384-ANA-G4N/E-1796647651-ANA-G4N/_`
- **Intent Branch:** `I-1796647355-hac-container-agent-stall-env-v2/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T15:56:35.000Z`
- **Evaluated Commit SHA:** `de5b26d8d0955f8b5e497318ad4fd017091e1c86`
- **Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merge-Base SHA:** `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `e5ee26ef51f1109b1a988f7da4bf92defdb7ca87` with the target
  branch)
- **Actual Tokens:** `149,778`
- **Execution Duration:** `779.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.10`             | `0.52`            | `1.58`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `70.47`            | `69.19`           | `1.28`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `70.47`            | `69.19`           | `1.28`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|2.10 - 0.52| = 1.58$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 75.0 + 0.5 \times 4.0 - 0.3 \times 2.10 - 9.00 + 9.85 = 70.47$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 4.0 - 0.3 \times 0.52 - 7.65 = 69.19$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 4.0 - 0.3 \times 0.52 - 7.65 = 69.19$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.28$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796647384-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 1.35$). The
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

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
