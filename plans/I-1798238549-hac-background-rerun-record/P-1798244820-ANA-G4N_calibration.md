# Plan Calibration Report: P-1798244820-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798238549-hac-background-rerun-record/P-1798244820-ANA-G4N.md`](P-1798244820-ANA-G4N.md)
- **Execution ID:** `E-1798245422-ANA-G4N`
- **Execution Branch:** `I-1798238549-hac-background-rerun-record/P-1798244820-ANA-G4N/E-1798245422-ANA-G4N/_`
- **Intent Branch:** `I-1798238549-hac-background-rerun-record/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T04:09:09.000Z`
- **Evaluated Commit SHA:** `bb48ba271c43f35ba124514f583f5cc8704079c7`
- **Base SHA:** `bd3eafb0b184e64b65f39b7065bbf0d827a34be2`
- **Merge-Base SHA:** `bd3eafb0b184e64b65f39b7065bbf0d827a34be2`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `bd3eafb0b184e64b65f39b7065bbf0d827a34be2` with the target
  branch)
- **Actual Tokens:** `933,774`
- **Execution Duration:** `6048.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.68`             | `1.00`            | `0.32`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.40`            | `3.04`            | `8.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `25.00`            | `21.25`           | `3.75`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.80`             | `4.80`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `63.03`            | `70.24`           | `7.20`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `63.03`            | `70.24`           | `7.20`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.68 - 1.00| = 0.32$
- **Entropy Error:** $|11.40 - 3.04| = 8.36$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|25.00 - 21.25| = 3.75$
- **Learning Value Error:** $|4.80 - 4.80| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.68 \times 90.0 + 0.5 \times 4.8 - 0.3 \times 11.40 - 25.00 + 27.85 = 63.03$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 4.8 - 0.3 \times 3.04 - 21.25 = 70.24$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 4.8 - 0.3 \times 3.04 - 21.25 = 70.24$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.20$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (13 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798244820-ANA-G4N` executed with minimal error ($p\_success\_error = 0.32$, $cost\_error = 3.75$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `61.9%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/review/background_rerun_checkout.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/background_suite_process.py`
- `apps/sandbox-executor/tests/flow/test_background_fail_closed.py`
- `apps/sandbox-executor/tests/flow/test_background_flaky_rerun.py`
- `apps/sandbox-executor/tests/flow/test_background_review_stage.py`
- `apps/sandbox-executor/tests/flow/test_background_test_measurement.py`
- `apps/sandbox-executor/tests/flow/helpers.py`
- `apps/sandbox-executor/tests/flow/conftest.py`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 18 changed file(s).

- Changed files checked: 18
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
