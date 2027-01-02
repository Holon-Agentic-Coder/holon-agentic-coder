# Plan Calibration Report: P-1798792337-ANA-G4N

- **Plan Reference:** [`plans/I-1798792283-agy-6-c2229/P-1798792337-ANA-G4N.md`](P-1798792337-ANA-G4N.md)
- **Execution ID:** `E-1798792608-ANA-G4N`
- **Execution Branch:** `I-1798792283-agy-6-c2229/P-1798792337-ANA-G4N/E-1798792608-ANA-G4N/_`
- **Intent Branch:** `I-1798792283-agy-6-c2229/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T09:32:57.000Z`
- **Evaluated Commit SHA:** `a235bcb518c0be26a9950f79af2d8f613a0ce085`
- **Base SHA:** `247eaf514928795228445c90d8fbe9ffc66ad322`
- **Merge-Base SHA:** `247eaf514928795228445c90d8fbe9ffc66ad322`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `485,232`
- **Execution Duration:** `1698.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.72`             | `1.00`            | `0.28`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.40`            | `3.04`            | `8.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `57.90`            | `65.94`           | `8.04`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `57.90`            | `65.94`           | `8.04`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.72 - 1.00| = 0.28$
- **Entropy Error:** $|11.40 - 3.04| = 8.36$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.72 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 11.40 - 24.00 + 21.87 = 57.90$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 20.40 = 65.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 20.40 = 65.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.04$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (16 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798792337-ANA-G4N` executed with minimal error ($p\_success\_error = 0.28$, $cost\_error = 3.60$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `76.2%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/flow/test_preserve_passing_execution_replan.py`
- `apps/sandbox-executor/tests/flow/test_pipeline_touch_set.py`
- `apps/sandbox-executor/tests/flow/stages/test_replan_checkpoints.py`
- `apps/sandbox-executor/tests/flow/stages/test_replan_request.py`
- `apps/sandbox-executor/tests/flow/stages/test_scope_widening_record.py`

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 21 changed file(s).

- Changed files checked: 21
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
