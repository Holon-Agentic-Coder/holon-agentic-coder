# Plan Calibration Report: P-1798298477-ANA-G4N-3

- **Plan Reference:**
  [`plans/I-1798291822-hac-split-ci-test-jobs/P-1798298088-ANA-G4N/P-1798298477-ANA-G4N-3.md`](P-1798298477-ANA-G4N-3.md)
- **Execution ID:** `E-1798369292-CLA-CO5.6`
- **Execution Branch:**
  `I-1798291822-hac-split-ci-test-jobs/P-1798298088-ANA-G4N/P-1798298477-ANA-G4N-3/E-1798369292-CLA-CO5.6/_`
- **Intent Branch:** `I-1798291822-hac-split-ci-test-jobs/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `claude-agent/claude-opus-5-6`
- **Evaluation Timestamp:** `2026-12-27T11:57:34.000Z`
- **Evaluated Commit SHA:** `d404b8e9f6d6371e302f10682071fed7cfd58a8e`
- **Base SHA:** `05586b013b18cca7f71e0d8c22559afce64634b8`
- **Merge-Base SHA:** `05586b013b18cca7f71e0d8c22559afce64634b8`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `4,095,388`
- **Execution Duration:** `2805.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.72`             | `1.00`            | `0.28`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `9.10`             | `3.04`            | `6.06`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `21.00`            | `17.85`           | `3.15`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `64.75`            | `73.74`           | `8.99`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `64.75`            | `73.74`           | `8.99`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.72 - 1.00| = 0.28$
- **Entropy Error:** $|9.10 - 3.04| = 6.06$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|21.00 - 17.85| = 3.15$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.72 \times 90.0 + 0.5 \times 5.0 - 0.3 \times 9.10 - 21.00 + 20.73 = 64.75$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 5.0 - 0.3 \times 3.04 - 17.85 = 73.74$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 5.0 - 0.3 \times 3.04 - 17.85 = 73.74$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.99$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (22 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798298477-ANA-G4N-3` executed with minimal error ($p\_success\_error = 0.28$, $cost\_error = 3.15$). The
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
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 54 changed file(s).

- Changed files checked: 54
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
