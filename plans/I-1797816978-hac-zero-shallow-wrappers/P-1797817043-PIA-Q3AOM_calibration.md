# Plan Calibration Report: P-1797817043-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797816978-hac-zero-shallow-wrappers/P-1797817043-PIA-Q3AOM.md`](P-1797817043-PIA-Q3AOM.md)
- **Execution ID:** `E-1797856043-PIA-Q3AOM`
- **Execution Branch:** `I-1797816978-hac-zero-shallow-wrappers/P-1797817043-PIA-Q3AOM/E-1797856043-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797816978-hac-zero-shallow-wrappers/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-23T04:24:27.000Z`
- **Evaluated Commit SHA:** `b996290599fbb6ae7f82cb337760f956f340f664`
- **Base SHA:** `40189fcfa3503153a408585d3b68f58b26da45e4`
- **Merge-Base SHA:** `40189fcfa3503153a408585d3b68f58b26da45e4`
- **Merged Commits:** `1`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.62`             | `1.00`            | `0.38`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `13.80`            | `3.04`            | `10.76`                               | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `88.00`            | `74.80`           | `13.20`                               | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `6.00`             | `6.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `-30.30`           | `5.29`            | `35.59`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `-30.30`           | `5.29`            | `35.59`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.62 - 1.00| = 0.38$
- **Entropy Error:** $|13.80 - 3.04| = 10.76$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|88.00 - 74.80| = 13.20$
- **Learning Value Error:** $|6.00 - 6.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.62 \times 78.0 + 0.5 \times 6.0 - 0.3 \times 13.80 - 88.00 + 10.48 = -30.30$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 6.0 - 0.3 \times 3.04 - 74.80 = 5.29$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 6.0 - 0.3 \times 3.04 - 74.80 = 5.29$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +35.59$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (241 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797817043-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.38$, $cost\_error = 13.20$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `91.6%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/test_shallow_wrappers.py`
- `apps/sandbox-executor/tests/test_shallow_wrappers_inlined.py`
- `apps/sandbox-executor/tests/test_shallow_wrappers_inlined_b2.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/whole_tree_ratchets.py`
- `apps/sandbox-executor/tests/test_whole_tree_ratchets_registry.py`
- `apps/sandbox-executor/src/sandbox_executor/entrypoint/local_hygiene_gate.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json`
- `apps/sandbox-executor/src/sandbox_executor/budgets.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_flow_worktree.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/_host_publish.py`
- `apps/sandbox-executor/src/sandbox_executor/cli/commands/review_fetch.py`
- `apps/sandbox-executor/src/sandbox_executor/e2e_guards.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/approval_fingerprint.py`
- `apps/sandbox-executor/src/sandbox_executor/git_flow.py`
- `apps/sandbox-executor/src/sandbox_executor/launcher/coherence.py`
- `apps/sandbox-executor/src/sandbox_executor/orchestration/slot_lifecycle.py`
- `apps/sandbox-executor/tests/test_artefacts.py`
- `apps/sandbox-executor/tests/test_flow_proxy_auto_spawn.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/github/shallow_wrapper_helpers.py`
- `apps/sandbox-executor/tests/flow/stages/test_replan_request.py`
- and 2 more

---

## 6. Review Churn

- **Full reviews:** `3`
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `5`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `4` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 950 changed file(s).

- Changed files checked: 950
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
