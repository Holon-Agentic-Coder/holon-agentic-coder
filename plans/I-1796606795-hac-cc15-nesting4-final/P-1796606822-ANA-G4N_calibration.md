# Plan Calibration Report: P-1796606822-ANA-G4N

- **Plan Reference:** [`plans/I-1796606795-hac-cc15-nesting4-final/P-1796606822-ANA-G4N.md`](P-1796606822-ANA-G4N.md)
- **Execution ID:** `E-1796607100-ANA-G4N`
- **Execution Branch:** `I-1796606795-hac-cc15-nesting4-final/P-1796606822-ANA-G4N/E-1796607100-ANA-G4N/_`
- **Intent Branch:** `I-1796606795-hac-cc15-nesting4-final/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T02:03:36.000Z`
- **Evaluated Commit SHA:** `49ce24ca81e972467f9a2afb39493369524619ea`
- **Base SHA:** `83ccf7d5860fae519dc7424edcfc2c8b4c01ccbf`
- **Merge-Base SHA:** `83ccf7d5860fae519dc7424edcfc2c8b4c01ccbf`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `83ccf7d5860fae519dc7424edcfc2c8b4c01ccbf` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.87`             | `1.00`            | `0.13`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.79`             | `0.83`            | `2.96`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.50`             | `6.38`            | `1.12`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `52.66`            | `49.87`           | `2.79`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `52.66`            | `49.87`           | `2.79`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.87 - 1.00| = 0.13$
- **Entropy Error:** $|3.79 - 0.83| = 2.96$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|7.50 - 6.38| = 1.12$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.87 \times 55.0 + 0.5 \times 3.0 - 0.3 \times 3.79 - 7.50 + 11.94 = 52.66$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 3.0 - 0.3 \times 0.83 - 6.38 = 49.87$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 3.0 - 0.3 \times 0.83 - 6.38 = 49.87$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.79$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.6` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796606822-ANA-G4N` executed with minimal error ($p\_success\_error = 0.13$, $cost\_error = 1.12$). The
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
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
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
