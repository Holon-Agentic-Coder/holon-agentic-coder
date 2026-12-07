# Plan Calibration Report: P-1796632080-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796632043-hac-inline-shallow-wrappers-s3/P-1796632080-ANA-G4N.md`](P-1796632080-ANA-G4N.md)
- **Execution ID:** `E-1796632394-ANA-G4N`
- **Execution Branch:** `I-1796632043-hac-inline-shallow-wrappers-s3/P-1796632080-ANA-G4N/E-1796632394-ANA-G4N/_`
- **Intent Branch:** `I-1796632043-hac-inline-shallow-wrappers-s3/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T09:28:48.000Z`
- **Evaluated Commit SHA:** `106a043bfa1cc1852e403cacea26f8d0f96b115e`
- **Base SHA:** `d417af94f9e9f924d6349735e687691972b32cdc`
- **Merge-Base SHA:** `d417af94f9e9f924d6349735e687691972b32cdc`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `d417af94f9e9f924d6349735e687691972b32cdc` with the target
  branch)
- **Actual Tokens:** `118,546`
- **Execution Duration:** `1128.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.40`             | `0.38`            | `2.02`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.00`             | `5.95`            | `1.05`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `50.15`            | `44.94`           | `5.21`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `50.15`            | `44.94`           | `5.21`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|2.40 - 0.38| = 2.02$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|7.00 - 5.95| = 1.05$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 2.40 - 7.00 + 11.87 = 50.15$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 0.38 - 5.95 = 44.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 0.38 - 5.95 = 44.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.21$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.1` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796632080-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.05$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `66.7%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/flow/github/test_ci_policy.py`
- `apps/sandbox-executor/tests/test_sidecar_scratch_location.py`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
