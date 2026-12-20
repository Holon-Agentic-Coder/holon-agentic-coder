# Plan Calibration Report: P-1797719756-ANA-G4N

- **Plan Reference:** [`plans/I-1797719547-hac-review-budget-resume/P-1797719756-ANA-G4N.md`](P-1797719756-ANA-G4N.md)
- **Execution ID:** `E-1797773746-ANA-G4N`
- **Execution Branch:** `I-1797719547-hac-review-budget-resume/P-1797719756-ANA-G4N/E-1797773746-ANA-G4N/_`
- **Intent Branch:** `I-1797719547-hac-review-budget-resume/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T14:53:41.000Z`
- **Evaluated Commit SHA:** `6db9ca2d4bfaddd2bbd5aab8e2dd9e0e1de68f10`
- **Base SHA:** `8d18f27770755aa16acf60efb6cd03a726ecca2e`
- **Merge-Base SHA:** `fcda68c0bb5336f1522e5c289a0f68098c0212ba`
- **Merged Commits:** `4`
- **Patch Size Base:** `target_merge_base` (merge-base `fcda68c0bb5336f1522e5c289a0f68098c0212ba` with the target
  branch)
- **Actual Tokens:** `337,389`
- **Execution Duration:** `1825.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.40`             | `1.13`            | `4.27`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `68.00`            | `68.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.70`             | `2.70`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `52.87`            | `57.11`           | `4.24`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `52.87`            | `57.11`           | `4.24`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|5.40 - 1.13| = 4.27$
- **Impact Error:** $|68.00 - 68.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.70 - 2.70| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 68.0 + 0.5 \times 2.7 - 0.3 \times 5.40 - 14.00 + 9.34 = 52.87$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 68.0 + 0.5 \times 2.7 - 0.3 \times 1.13 - 11.90 = 57.11$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 68.0 + 0.5 \times 2.7 - 0.3 \times 1.13 - 11.90 = 57.11$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +4.24$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.6` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797719756-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.10$). The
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
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
