# Plan Calibration Report: P-1798290544-ANA-G4N

- **Plan Reference:** [`plans/I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N.md`](P-1798290544-ANA-G4N.md)
- **Execution ID:** `E-1798291935-ANA-G4N`
- **Execution Branch:** `I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N/E-1798291935-ANA-G4N/_`
- **Intent Branch:** `I-1798290487-hac-streamed-fixes-kept/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `claude-agent/claude-opus-5-6`
- **Evaluation Timestamp:** `2026-12-27T06:56:04.000Z`
- **Evaluated Commit SHA:** `13ceaa1ff9449377371dcfca69aaa7112d8929e2`
- **Base SHA:** `9539c37c9685ee49ed05d6bbdfe122aec9441073`
- **Merge-Base SHA:** `9539c37c9685ee49ed05d6bbdfe122aec9441073`
- **Merged Commits:** `19`
- **Patch Size Base:** `target_merge_base` (merge-base `9539c37c9685ee49ed05d6bbdfe122aec9441073` with the target
  branch)
- **Actual Tokens:** `1,107,676`
- **Execution Duration:** `578.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.00`             | `3.04`            | `3.96`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `16.00`            | `13.60`           | `2.40`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `79.76`            | `77.49`           | `2.27`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `79.76`            | `77.49`           | `2.27`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|7.00 - 3.04| = 3.96$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|16.00 - 13.60| = 2.40$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 90.0 + 0.5 \times 4.0 - 0.3 \times 7.00 - 16.00 + 22.96 = 79.76$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 13.60 = 77.49$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 13.60 = 77.49$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.27$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (20 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798290544-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 2.40$). The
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

- **Full reviews:** `18`
- **Scoped reviews:** `18`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `7`
- **Pipeline reruns:** `2`
- **Non-defect churn (target merge):** `6`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `2`
- **Review iterations:** `15` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 27 changed file(s).

- Changed files checked: 27
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
