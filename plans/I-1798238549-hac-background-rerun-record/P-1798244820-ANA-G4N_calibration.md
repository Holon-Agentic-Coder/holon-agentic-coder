# Plan Calibration Report: P-1798244820-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798238549-hac-background-rerun-record/P-1798244820-ANA-G4N.md`](P-1798244820-ANA-G4N.md)
- **Execution ID:** `E-1798245422-ANA-G4N`
- **Execution Branch:** `I-1798238549-hac-background-rerun-record/P-1798244820-ANA-G4N/E-1798245422-ANA-G4N/_`
- **Intent Branch:** `I-1798238549-hac-background-rerun-record/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T07:01:48.000Z`
- **Evaluated Commit SHA:** `9327cbb855d0d02752df4f08edcdb83061d3297b`
- **Base SHA:** `236ff311b9c558a2ae9b2c99573f51594fb6ee90`
- **Merge-Base SHA:** `236ff311b9c558a2ae9b2c99573f51594fb6ee90`
- **Merged Commits:** `4`
- **Patch Size Base:** `target_merge_base` (merge-base `236ff311b9c558a2ae9b2c99573f51594fb6ee90` with the target
  branch)
- **Actual Tokens:** `446,052`
- **Execution Duration:** `2219.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.74`             | `1.00`            | `0.26`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.10`             | `3.04`            | `5.06`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.20`             | `3.20`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `75.12`            | `75.39`           | `0.27`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `75.12`            | `75.39`           | `0.27`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.74 - 1.00| = 0.26$
- **Entropy Error:** $|8.10 - 3.04| = 5.06$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|3.20 - 3.20| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.74 \times 90.0 + 0.5 \times 3.2 - 0.3 \times 8.10 - 18.00 + 27.35 = 75.12$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 3.2 - 0.3 \times 3.04 - 15.30 = 75.39$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 3.2 - 0.3 \times 3.04 - 15.30 = 75.39$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.27$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (19 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798244820-ANA-G4N` executed with minimal error ($p\_success\_error = 0.26$, $cost\_error = 2.70$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `82.6%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/review/background_rerun_checkout.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/background_suite_process.py`
- `apps/sandbox-executor/tests/flow/helpers.py`
- `apps/sandbox-executor/tests/flow/conftest.py`

---

## 6. Review Churn

- **Full reviews:** `4`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 25 changed file(s).

- Changed files checked: 25
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
