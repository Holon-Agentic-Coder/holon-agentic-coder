# Plan Calibration Report: P-1798275983-ANA-G4N

- **Plan Reference:** [`plans/I-1798275933-hac-targeted-default/P-1798275983-ANA-G4N.md`](P-1798275983-ANA-G4N.md)
- **Execution ID:** `E-1798276599-ANA-G4N`
- **Execution Branch:** `I-1798275933-hac-targeted-default/P-1798275983-ANA-G4N/E-1798276599-ANA-G4N/_`
- **Intent Branch:** `I-1798275933-hac-targeted-default/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `claude-agent/claude-fable-5-2`
- **Evaluation Timestamp:** `2026-12-29T18:13:19.000Z`
- **Evaluated Commit SHA:** `6c5322b4bbbbdebd4432575205b68f893d4a16d5`
- **Base SHA:** `8077be08ccac108a1c14ab4e5133708b0ba75a18`
- **Merge-Base SHA:** `8077be08ccac108a1c14ab4e5133708b0ba75a18`
- **Merged Commits:** `22`
- **Patch Size Base:** `target_merge_base` (merge-base `8077be08ccac108a1c14ab4e5133708b0ba75a18` with the target
  branch)
- **Actual Tokens:** `28,212,553`
- **Execution Duration:** `6365.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.40`             | `1.00`            | `0.60`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `14.70`            | `3.04`            | `11.66`                               | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `30.98`            | `70.94`           | `39.96`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `30.98`            | `70.94`           | `39.96`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.40 - 1.00| = 0.60$
- **Entropy Error:** $|14.70 - 3.04| = 11.66$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.40 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 14.70 - 24.00 + 21.14 = 30.98$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 20.40 = 70.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 20.40 = 70.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +39.96$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (69 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798275983-ANA-G4N` executed with minimal error ($p\_success\_error = 0.60$, $cost\_error = 3.60$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `91.9%`
- **Recall (changed files the touch set covered):** `98.6%`

Changed files outside the touch set:

- `apps/sandbox-executor/tests/test_suite_run_record.py`

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/review/background_stage_lifetime.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/github/ci.py`
- `apps/sandbox-executor/tests/flow/test_end_of_flow_sync.py`
- `apps/sandbox-executor/tests/flow/test_conflict_resolver_role.py`
- `apps/sandbox-executor/tests/flow/github/test_ci_head_checks.py`
- `apps/sandbox-executor/tests/test_calibration_follow_up.py`

---

## 6. Review Churn

- **Full reviews:** `19`
- **Scoped reviews:** `8`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `9`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `5`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `10` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 74 changed file(s).

- Changed files checked: 74
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
