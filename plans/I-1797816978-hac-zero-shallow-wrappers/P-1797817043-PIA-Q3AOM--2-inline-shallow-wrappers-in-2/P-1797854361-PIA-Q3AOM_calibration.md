# Plan Calibration Report: P-1797854361-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797816978-hac-zero-shallow-wrappers/P-1797817043-PIA-Q3AOM--2-inline-shallow-wrappers-in-2/P-1797854361-PIA-Q3AOM.md`](P-1797854361-PIA-Q3AOM.md)
- **Execution ID:** `E-1797854514-PIA-Q3AOM`
- **Execution Branch:**
  `I-1797816978-hac-zero-shallow-wrappers/P-1797817043-PIA-Q3AOM--2-inline-shallow-wrappers-in-2/P-1797854361-PIA-Q3AOM/E-1797854514-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797816978-hac-zero-shallow-wrappers/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-21T12:22:00.000Z`
- **Evaluated Commit SHA:** `0291b44c15ce6c5b4a6bb4662b320548ae4693e5`
- **Base SHA:** `a4441cb749a4f7820b79f59f82880ce0e4dc604d`
- **Merge-Base SHA:** `a4441cb749a4f7820b79f59f82880ce0e4dc604d`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `621.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.30`             | `1.47`            | `6.83`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `23.00`            | `19.55`           | `3.45`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `48.64`            | `53.76`           | `5.12`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `48.64`            | `53.76`           | `5.12`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|8.30 - 1.47| = 6.83$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|23.00 - 19.55| = 3.45$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 72.0 + 0.5 \times 3.5 - 0.3 \times 8.30 - 23.00 + 13.34 = 48.64$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 3.5 - 0.3 \times 1.47 - 19.55 = 53.76$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 3.5 - 0.3 \times 1.47 - 19.55 = 53.76$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.12$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.8` (18 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797854361-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 3.45$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `75.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/cli/commands/review_fetch.py`
- `apps/sandbox-executor/tests/cli/conftest.py`
- `apps/sandbox-executor/tests/cli/test_flow_terminal_gate_calibration.py`
- `apps/sandbox-executor/tests/orchestration/test_watch_slots_flow_registry.py`
- `apps/sandbox-executor/tests/orchestration/test_watch_slots_table_mode.py`
- `apps/sandbox-executor/tests/orchestration/test_zero_llm_orchestration.py`

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 73 changed file(s).

- Changed files checked: 73
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
