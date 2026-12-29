# Plan Calibration Report: P-1797834140-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797834090-hac-amended-subintent-resume/P-1797834140-PIA-Q3AOM.md`](P-1797834140-PIA-Q3AOM.md)
- **Execution ID:** `E-1797834333-PIA-Q3AOM`
- **Execution Branch:** `I-1797834090-hac-amended-subintent-resume/P-1797834140-PIA-Q3AOM/E-1797834333-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797834090-hac-amended-subintent-resume/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-21T07:12:00.000Z`
- **Evaluated Commit SHA:** `689b27fb313b90d2f5dafa959614f5ce0dee4d7a`
- **Base SHA:** `036cb0d4f96283dba14fa0b3f22f52a6568c1cfd`
- **Merge-Base SHA:** `036cb0d4f96283dba14fa0b3f22f52a6568c1cfd`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1485.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.62`             | `1.00`            | `0.38`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `9.50`             | `2.46`            | `7.04`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `34.62`            | `51.36`           | `16.74`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `34.62`            | `51.36`           | `16.74`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.62 - 1.00| = 0.38$
- **Entropy Error:** $|9.50 - 2.46| = 7.04$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.62 \times 62.0 + 0.5 \times 4.0 - 0.3 \times 9.50 - 14.00 + 11.03 = 34.62$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 4.0 - 0.3 \times 2.46 - 11.90 = 51.36$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 4.0 - 0.3 \times 2.46 - 11.90 = 51.36$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +16.74$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `8.1` (18 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797834140-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.38$, $cost\_error = 2.10$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `60.7%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/stages/decomposition.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/pipeline_replan.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_amend_record.py`
- `apps/sandbox-executor/tests/flow/stages/test_children.py`
- `apps/sandbox-executor/tests/flow/stages/test_children_repairs_base.py`
- `apps/sandbox-executor/tests/flow/stages/test_execute_touch_set.py`
- `apps/sandbox-executor/tests/flow/test_child_progress.py`
- `apps/sandbox-executor/tests/flow/test_intent_refresh_scope_expansion.py`
- `apps/sandbox-executor/tests/flow/test_pipeline_touch_set.py`
- `apps/sandbox-executor/tests/flow/decomposition_fakes.py`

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
comment(s) across 23 changed file(s).

- Changed files checked: 23
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
