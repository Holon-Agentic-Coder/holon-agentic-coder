# Plan Calibration Report: P-1798285358-ANA-G4N

- **Plan Reference:** [`plans/I-1798285307-hac-review-copy-timeout/P-1798285358-ANA-G4N.md`](P-1798285358-ANA-G4N.md)
- **Execution ID:** `E-1798285649-ANA-G4N`
- **Execution Branch:** `I-1798285307-hac-review-copy-timeout/P-1798285358-ANA-G4N/E-1798285649-ANA-G4N/_`
- **Intent Branch:** `I-1798285307-hac-review-copy-timeout/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T15:16:12.000Z`
- **Evaluated Commit SHA:** `dedd78c886ff818d66096ae0dda512a37384c25a`
- **Base SHA:** `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf`
- **Merge-Base SHA:** `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf` with the target
  branch)
- **Actual Tokens:** `311,384`
- **Execution Duration:** `1051.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.80`             | `3.04`            | `4.76`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `74.05`            | `66.19`           | `7.86`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `74.05`            | `66.19`           | `7.86`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|7.80 - 3.04| = 4.76$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 85.0 + 0.5 \times 5.0 - 0.3 \times 7.80 - 24.00 + 25.64 = 74.05$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 5.0 - 0.3 \times 3.04 - 20.40 = 66.19$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 5.0 - 0.3 \times 3.04 - 20.40 = 66.19$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -7.86$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (14 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798285358-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 3.60$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `93.3%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/review/stall_guard.py`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 20 changed file(s).

- Changed files checked: 20
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
