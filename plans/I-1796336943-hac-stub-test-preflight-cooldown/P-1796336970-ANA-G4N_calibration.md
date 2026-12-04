# Plan Calibration Report: P-1796336970-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796336943-hac-stub-test-preflight-cooldown/P-1796336970-ANA-G4N.md`](P-1796336970-ANA-G4N.md)
- **Execution ID:** `E-1796337164-ANA-G4N`
- **Execution Branch:** `I-1796336943-hac-stub-test-preflight-cooldown/P-1796336970-ANA-G4N/E-1796337164-ANA-G4N/_`
- **Intent Branch:** `I-1796336943-hac-stub-test-preflight-cooldown/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T23:28:46.000Z`
- **Evaluated Commit SHA:** `2c03973a678e22cbbd2df38987343f93f90e36f4`
- **Base SHA:** `063d0f67dca877d5588ebf1766a39824c7f1c814`
- **Merge-Base SHA:** `063d0f67dca877d5588ebf1766a39824c7f1c814`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `063d0f67dca877d5588ebf1766a39824c7f1c814` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.66`             | `0.17`            | `1.49`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate            |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `35.45`            | `40.85`           | `5.40`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `35.45`            | `40.85`           | `5.40`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|1.66 - 0.17| = 1.49$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 45.0 + 0.5 \times 2.0 - 0.3 \times 1.66 - 6.00 = 35.45$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 2.0 - 0.3 \times 0.17 - 5.10 = 40.85$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 2.0 - 0.3 \times 0.17 - 5.10 = 40.85$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.40$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.4` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796336970-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 0.90$). The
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
- **Scoped reviews:** `0`
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
