# Plan Calibration Report: P-1797469310-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797336872-hac-streaming-resolvers/P-1797469310-PIA-Q3AOM.md`](P-1797469310-PIA-Q3AOM.md)
- **Execution ID:** `E-1797469655-PIA-Q3AOM`
- **Execution Branch:** `I-1797336872-hac-streaming-resolvers/P-1797469310-PIA-Q3AOM/E-1797469655-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797336872-hac-streaming-resolvers/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T04:24:36.000Z`
- **Evaluated Commit SHA:** `06b43713830b2889f49bd3a87ffd5e394085c27a`
- **Base SHA:** `ff630c099f07218eafb1034c067e4827b2c1a529`
- **Merge-Base SHA:** `ff630c099f07218eafb1034c067e4827b2c1a529`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `ff630c099f07218eafb1034c067e4827b2c1a529` with the target
  branch)
- **Execution Duration:** `4201.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.75`             | `1.00`            | `0.25`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `14.00`            | `1.69`            | `12.31`                               | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `20.50`            | `17.43`           | `3.07`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `47.59`            | `64.56`           | `16.97`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `47.59`            | `64.56`           | `16.97`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.75 - 1.00| = 0.25$
- **Entropy Error:** $|14.00 - 1.69| = 12.31$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|20.50 - 17.43| = 3.07$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.75 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 14.00 - 20.50 + 9.80 = 47.59$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 1.69 - 17.43 = 64.56$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 1.69 - 17.43 = 64.56$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +16.97$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.5` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797469310-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.25$, $cost\_error = 3.07$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `71.4%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/review/loop.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/loop_state.py`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
