# Plan Calibration Report: P-1797810357-ANA-G4N

- **Plan Reference:** [`plans/I-1797810293-hac-review-verdict-churn/P-1797810357-ANA-G4N.md`](P-1797810357-ANA-G4N.md)
- **Execution ID:** `E-1798535827-CLA-CF5.2`
- **Execution Branch:** `I-1797810293-hac-review-verdict-churn/P-1797810357-ANA-G4N/E-1798535827-CLA-CF5.2/_`
- **Intent Branch:** `I-1797810293-hac-review-verdict-churn/_`
- **Evaluating Agent:** `claude-agent/claude-fable-5-2`
- **Plan Agent:** `claude-agent/claude-fable-5-2`
- **Evaluation Timestamp:** `2026-12-29T10:51:15.000Z`
- **Evaluated Commit SHA:** `52649e6d9bea937f9688f9b8bc2800ef305c4ff0`
- **Base SHA:** `9850dc0ffcf4e2b6e393936395fc4823e1f85603`
- **Merge-Base SHA:** `9850dc0ffcf4e2b6e393936395fc4823e1f85603`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `1,860,742`
- **Execution Duration:** `957.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.86`             | `0.83`            | `3.03`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `44.00`            | `44.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `51.10`            | `38.95`           | `12.15`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `51.10`            | `38.95`           | `12.15`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|3.86 - 0.83| = 3.03$
- **Impact Error:** $|44.00 - 44.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 44.0 + 0.5 \times 4.0 - 0.3 \times 3.86 - 8.00 + 20.86 = 51.10$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 44.0 + 0.5 \times 4.0 - 0.3 \times 0.83 - 6.80 = 38.95$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 44.0 + 0.5 \times 4.0 - 0.3 \times 0.83 - 6.80 = 38.95$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -12.15$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.6` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797810357-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.20$). The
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
- **Scoped reviews:** `3`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `4` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
