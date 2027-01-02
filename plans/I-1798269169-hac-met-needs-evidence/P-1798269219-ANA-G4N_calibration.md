# Plan Calibration Report: P-1798269219-ANA-G4N

- **Plan Reference:** [`plans/I-1798269169-hac-met-needs-evidence/P-1798269219-ANA-G4N.md`](P-1798269219-ANA-G4N.md)
- **Execution ID:** `E-1798271234-CLA-CF5.2`
- **Execution Branch:** `I-1798269169-hac-met-needs-evidence/P-1798269219-ANA-G4N/E-1798271234-CLA-CF5.2/_`
- **Intent Branch:** `I-1798269169-hac-met-needs-evidence/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-27T01:37:50.000Z`
- **Evaluated Commit SHA:** `af8348caa15aa6f2ef759c31ae41a5651c3ac43a`
- **Base SHA:** `e95a89de353f9ac04fe4742d70e2aa0979688523`
- **Merge-Base SHA:** `e95a89de353f9ac04fe4742d70e2aa0979688523`
- **Merged Commits:** `8`
- **Patch Size Base:** `target_merge_base` (merge-base `e95a89de353f9ac04fe4742d70e2aa0979688523` with the target
  branch)
- **Actual Tokens:** `6,598,784`
- **Execution Duration:** `2755.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.72`             | `1.00`            | `0.28`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.50`            | `3.04`            | `8.46`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `52.00`            | `52.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `49.59`            | `41.44`           | `8.16`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `49.59`            | `41.44`           | `8.16`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.72 - 1.00| = 0.28$
- **Entropy Error:** $|11.50 - 3.04| = 8.46$
- **Impact Error:** $|52.00 - 52.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.72 \times 52.0 + 0.5 \times 4.5 - 0.3 \times 11.50 - 14.00 + 27.36 = 49.59$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 52.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 11.90 = 41.44$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 52.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 11.90 = 41.44$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -8.16$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (33 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798269219-ANA-G4N` executed with minimal error ($p\_success\_error = 0.28$, $cost\_error = 2.10$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `91.4%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json`
- `apps/sandbox-executor/tests/cli/test_flow_terminal_release.py`
- `apps/sandbox-executor/tests/test_git_retry_missing_object_wordings.py`

---

## 6. Review Churn

- **Full reviews:** `12`
- **Scoped reviews:** `11`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `6`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `4`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `5` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 39 changed file(s).

- Changed files checked: 39
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
