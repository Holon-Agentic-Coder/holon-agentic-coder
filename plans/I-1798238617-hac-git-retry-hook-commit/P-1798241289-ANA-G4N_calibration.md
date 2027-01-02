# Plan Calibration Report: P-1798241289-ANA-G4N

- **Plan Reference:** [`plans/I-1798238617-hac-git-retry-hook-commit/P-1798241289-ANA-G4N.md`](P-1798241289-ANA-G4N.md)
- **Execution ID:** `E-1798241666-ANA-G4N`
- **Execution Branch:** `I-1798238617-hac-git-retry-hook-commit/P-1798241289-ANA-G4N/E-1798241666-ANA-G4N/_`
- **Intent Branch:** `I-1798238617-hac-git-retry-hook-commit/_`
- **Evaluating Agent:** `claude-agent/claude-fable-5-2`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T08:17:10.000Z`
- **Evaluated Commit SHA:** `40621576870558490c219f2c35eef1b5dd79e72b`
- **Base SHA:** `8ca9053e314f54924cab4b00f1e5111a347ab88d`
- **Merge-Base SHA:** `8ca9053e314f54924cab4b00f1e5111a347ab88d`
- **Merged Commits:** `5`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `185,068`
- **Execution Duration:** `1667.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `3.30`             | `1.89`            | `1.41`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `36.00`            | `36.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `5.50`             | `4.67`            | `0.83`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.60`             | `1.60`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `54.06`            | `31.56`           | `22.50`                               | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `54.06`            | `31.56`           | `22.50`                               | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|3.30 - 1.89| = 1.41$
- **Impact Error:** $|36.00 - 36.00| = 0.00$
- **Cost Error:** $|5.50 - 4.67| = 0.83$
- **Learning Value Error:** $|1.60 - 1.60| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 36.0 + 0.5 \times 1.6 - 0.3 \times 3.30 - 5.50 + 27.35 = 54.06$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 36.0 + 0.5 \times 1.6 - 0.3 \times 1.89 - 4.67 = 31.56$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 36.0 + 0.5 \times 1.6 - 0.3 \times 1.89 - 4.67 = 31.56$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -22.50$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.2` (9 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798241289-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 0.83$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `40.9%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/git_commit_options.py`
- `apps/sandbox-executor/src/sandbox_executor/git_hook_reach.py`
- `apps/sandbox-executor/src/sandbox_executor/git_filter_reach.py`
- `apps/sandbox-executor/src/sandbox_executor/git_index_entries.py`
- `apps/sandbox-executor/src/sandbox_executor/git_caller_content.py`
- `apps/sandbox-executor/src/sandbox_executor/git_landed_commit.py`
- `apps/sandbox-executor/src/sandbox_executor/git_retry_proof.py`
- `apps/sandbox-executor/src/sandbox_executor/git_retry_record.py`
- `apps/sandbox-executor/tests/test_git_retry_hook_made_commit.py`
- `apps/sandbox-executor/tests/test_git_retry_landed_commit.py`
- `apps/sandbox-executor/tests/test_git_retry_hooks_and_bare.py`
- `apps/sandbox-executor/tests/test_git_retry_proof.py`
- `apps/sandbox-executor/tests/test_git_object_retry.py`

---

## 6. Review Churn

- **Full reviews:** `5`
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 15 changed file(s).

- Changed files checked: 15
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
