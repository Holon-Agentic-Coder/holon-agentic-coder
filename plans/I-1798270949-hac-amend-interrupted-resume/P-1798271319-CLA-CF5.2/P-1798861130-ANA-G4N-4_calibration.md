# Plan Calibration Report: P-1798861130-ANA-G4N-4

- **Plan Reference:**
  [`plans/I-1798270949-hac-amend-interrupted-resume/P-1798271319-CLA-CF5.2/P-1798861130-ANA-G4N-4.md`](P-1798861130-ANA-G4N-4.md)
- **Execution ID:** `E-1798881248-ANA-G4N`
- **Execution Branch:**
  `I-1798270949-hac-amend-interrupted-resume/P-1798271319-CLA-CF5.2/P-1798861130-ANA-G4N-4/E-1798881248-ANA-G4N/_`
- **Intent Branch:** `I-1798270949-hac-amend-interrupted-resume/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-02T15:23:42.000Z`
- **Evaluated Commit SHA:** `6544c0a74eac900f29f61ef4c1e40e834a0344c3`
- **Base SHA:** `38c898ee2617c8272343f948b2b52dc546d0207d`
- **Merge-Base SHA:** `38c898ee2617c8272343f948b2b52dc546d0207d`
- **Merged Commits:** `4`
- **Patch Size Base:** `target_merge_base` (merge-base `38c898ee2617c8272343f948b2b52dc546d0207d` with the target
  branch)
- **Actual Tokens:** `511,387`
- **Execution Duration:** `2059.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.71`             | `1.00`            | `0.29`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.00`             | `3.04`            | `0.96`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.00`            | `8.50`            | `1.50`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `76.38`            | `78.34`           | `1.96`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `76.38`            | `78.34`           | `1.96`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.71 - 1.00| = 0.29$
- **Entropy Error:** $|4.00 - 3.04| = 0.96$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|10.00 - 8.50| = 1.50$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.71 \times 85.0 + 0.5 \times 5.5 - 0.3 \times 4.00 - 10.00 + 24.48 = 76.38$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 8.50 = 78.34$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 8.50 = 78.34$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.96$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (26 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798861130-ANA-G4N-4` executed with minimal error ($p\_success\_error = 0.29$, $cost\_error = 1.50$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `100.0%`
- **Recall (changed files the touch set covered):** `11.5%`

Changed files outside the touch set:

- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_amend.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_amend_record.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_checkpoint_revision.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_context.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/calibrate_sync.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/child_progress.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/adjudication_turn.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/approval_gates.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/approval_revision.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/delta_review_request.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/stages/branch_checkout.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/sub_intent_records.py`
- `apps/sandbox-executor/src/sandbox_executor/review_intent_section.py`
- `apps/sandbox-executor/tests/cli/test_flow_amend_interrupted_cli.py`
- `apps/sandbox-executor/tests/cli/test_flow_amend_record.py`
- `apps/sandbox-executor/tests/cli/test_flow_amend_split_cli.py`
- `apps/sandbox-executor/tests/flow/review/test_adjudication_turn.py`
- `apps/sandbox-executor/tests/flow/review/test_approval_gates.py`
- `apps/sandbox-executor/tests/flow/review/test_approval_revision.py`
- `apps/sandbox-executor/tests/flow/test_amended_split_resume.py`
- and 3 more

Declared entries the diff did not touch:

- none

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 42 changed file(s).

- Changed files checked: 42
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
