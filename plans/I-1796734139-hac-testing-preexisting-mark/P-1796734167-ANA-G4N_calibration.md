# Plan Calibration Report: P-1796734167-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796734139-hac-testing-preexisting-mark/P-1796734167-ANA-G4N.md`](P-1796734167-ANA-G4N.md)
- **Execution ID:** `E-1796735794-CLA-CF5.2`
- **Execution Branch:** `I-1796734139-hac-testing-preexisting-mark/P-1796734167-ANA-G4N/E-1796735794-CLA-CF5.2/_`
- **Intent Branch:** `I-1796734139-hac-testing-preexisting-mark/_`
- **Evaluating Agent:** `claude-agent/claude-fable-5-2`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-08T14:30:10.000Z`
- **Evaluated Commit SHA:** `7dd995f424086b58ae1000ade301ad73ccfb4b7b`
- **Base SHA:** `4253a1e481dc1f15c593fd9de3883371efc3f5f6`
- **Merge-Base SHA:** `4253a1e481dc1f15c593fd9de3883371efc3f5f6`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `4,586,151`
- **Execution Duration:** `1178.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.20`             | `2.33`            | `3.87`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `76.00`            | `76.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.50`             | `8.07`            | `1.43`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `68.39`            | `69.48`           | `1.09`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `68.39`            | `69.48`           | `1.09`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|6.20 - 2.33| = 3.87$
- **Impact Error:** $|76.00 - 76.00| = 0.00$
- **Cost Error:** $|9.50 - 8.07| = 1.43$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 76.0 + 0.5 \times 4.5 - 0.3 \times 6.20 - 9.50 + 12.14 = 68.39$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 76.0 + 0.5 \times 4.5 - 0.3 \times 2.33 - 8.07 = 69.48$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 76.0 + 0.5 \times 4.5 - 0.3 \times 2.33 - 8.07 = 69.48$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.09$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `7.7` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796734167-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.43$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `83.3%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/test_resolver_pre_existing.py`
- `apps/sandbox-executor/tests/flow/test_review_local_tests.py`

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 16 changed file(s).

- Changed files checked: 16
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
