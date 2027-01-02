# Plan Calibration Report: P-1798298477-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1798291822-hac-split-ci-test-jobs/P-1798298088-ANA-G4N/P-1798298477-ANA-G4N-2.md`](P-1798298477-ANA-G4N-2.md)
- **Execution ID:** `E-1798355317-CLA-CO5.6`
- **Execution Branch:**
  `I-1798291822-hac-split-ci-test-jobs/P-1798298088-ANA-G4N/P-1798298477-ANA-G4N-2/E-1798355317-CLA-CO5.6/_`
- **Intent Branch:** `I-1798291822-hac-split-ci-test-jobs/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `claude-agent/claude-opus-5-6`
- **Evaluation Timestamp:** `2026-12-27T10:45:36.000Z`
- **Evaluated Commit SHA:** `b77865c0510395efa2019490b750562778a03619`
- **Base SHA:** `e6ecf9a8fed0cef21d64d6fb647b1bbf4d50713f`
- **Merge-Base SHA:** `e6ecf9a8fed0cef21d64d6fb647b1bbf4d50713f`
- **Merged Commits:** `6`
- **Patch Size Base:** `target_merge_base` (merge-base `e6ecf9a8fed0cef21d64d6fb647b1bbf4d50713f` with the target
  branch)
- **Actual Tokens:** `2,556,829`
- **Execution Duration:** `987.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.45`             | `3.04`            | `4.41`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `17.50`            | `14.88`           | `2.62`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `73.20`            | `71.21`           | `1.99`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `73.20`            | `71.21`           | `1.99`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|7.45 - 3.04| = 4.41$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|17.50 - 14.88| = 2.62$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 7.45 - 17.50 + 22.09 = 73.20$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 14.88 = 71.21$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 14.88 = 71.21$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.99$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (32 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798298477-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 2.62$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `95.8%`
- **Recall (changed files the touch set covered):** `71.9%`

Changed files outside the touch set:

- `apps/sandbox-executor/tests/ci_timing_fixtures.py`
- `apps/sandbox-executor/tests/test_ci_timing_record.py`
- `apps/sandbox-executor/tests/test_final_head_timing_rerun.py`
- `apps/sandbox-executor/tests/test_unit_shard_balance.py`
- `scripts/ci_bookkeeping_gate_job.py`
- `scripts/ci_timing_gate.py`
- `scripts/ci_timing_shards.py`
- `scripts/unit_test_shard.py`
- `scripts/unit_test_timings.json`

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/test_ci_bookkeeping_chain.py`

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
comment(s) across 43 changed file(s).

- Changed files checked: 43
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
