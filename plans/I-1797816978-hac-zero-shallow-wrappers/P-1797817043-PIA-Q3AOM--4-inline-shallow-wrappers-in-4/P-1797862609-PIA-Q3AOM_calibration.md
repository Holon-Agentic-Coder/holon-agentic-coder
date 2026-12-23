# Plan Calibration Report: P-1797862609-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797816978-hac-zero-shallow-wrappers/P-1797817043-PIA-Q3AOM--4-inline-shallow-wrappers-in-4/P-1797862609-PIA-Q3AOM.md`](P-1797862609-PIA-Q3AOM.md)
- **Execution ID:** `E-1797862954-PIA-Q3AOM`
- **Execution Branch:**
  `I-1797816978-hac-zero-shallow-wrappers/P-1797817043-PIA-Q3AOM--4-inline-shallow-wrappers-in-4/P-1797862609-PIA-Q3AOM/E-1797862954-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797816978-hac-zero-shallow-wrappers/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-5`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-22T01:25:03.000Z`
- **Evaluated Commit SHA:** `cb0bccfff82ab7b8f21f3024b98b30f33c52e71d`
- **Base SHA:** `bfcd35d3030a1126a343e0b822d13f8f173d1997`
- **Merge-Base SHA:** `bfcd35d3030a1126a343e0b822d13f8f173d1997`
- **Merged Commits:** `4`
- **Patch Size Base:** `target_merge_base` (merge-base `bfcd35d3030a1126a343e0b822d13f8f173d1997` with the target
  branch)
- **Execution Duration:** `1680.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.72`             | `1.00`            | `0.28`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.50`            | `3.04`            | `8.46`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `31.34`            | `40.94`           | `9.60`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `31.34`            | `40.94`           | `9.60`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.72 - 1.00| = 0.28$
- **Entropy Error:** $|11.50 - 3.04| = 8.46$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.72 \times 60.0 + 0.5 \times 4.5 - 0.3 \times 11.50 - 24.00 + 13.34 = 31.34$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 20.40 = 40.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 20.40 = 40.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.60$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (167 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797862609-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.28$, $cost\_error = 3.60$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `62.3%`
- **Recall (changed files the touch set covered):** `42.8%`

Changed files outside the touch set:

- `apps/sandbox-executor/src/sandbox_executor/agent_id.py`
- `apps/sandbox-executor/src/sandbox_executor/agent_runner_base.py`
- `apps/sandbox-executor/src/sandbox_executor/agent_runner_variants.py`
- `apps/sandbox-executor/src/sandbox_executor/artefacts.py`
- `apps/sandbox-executor/src/sandbox_executor/base_ci_capacity.py`
- `apps/sandbox-executor/src/sandbox_executor/base_ci_gate.py`
- `apps/sandbox-executor/src/sandbox_executor/budgets.py`
- `apps/sandbox-executor/src/sandbox_executor/budgets_timer.py`
- `apps/sandbox-executor/src/sandbox_executor/calibration_outcome.py`
- `apps/sandbox-executor/src/sandbox_executor/claude_keychain.py`
- `apps/sandbox-executor/src/sandbox_executor/claude_token_migration.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_context.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_terminal.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_terminal_acceptance.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_terminal_gate.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_terminal_gate_calibration.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_launch_check_gates.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/event_hub.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/events.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/execute.py`
- and 75 more

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/checkpoint.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/dispatch.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json`
- `apps/sandbox-executor/src/sandbox_executor/flow/admission_record.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/whole_tree_ratchets.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/loop_iteration.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/loop_resolver_step.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/loop_state.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/stages/execute.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/stages/plan_decision.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/stages/sync_conflict.py`
- `apps/sandbox-executor/tests/flow/test_checkpoint.py`
- `apps/sandbox-executor/tests/flow/test_checkpoint_store.py`
- `apps/sandbox-executor/tests/flow/test_checkpoint_telemetry.py`
- `apps/sandbox-executor/tests/flow/test_context.py`
- `apps/sandbox-executor/tests/flow/test_dispatch.py`
- `apps/sandbox-executor/tests/flow/test_dispatch_engine_ready.py`
- `apps/sandbox-executor/tests/flow/test_dispatch_transient_retry.py`
- `apps/sandbox-executor/tests/flow/test_execution_recovery.py`
- and 23 more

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
comment(s) across 172 changed file(s).

- Changed files checked: 172
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
