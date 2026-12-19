# Plan Calibration Report: P-1797646921-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797646747-hac-timing-red-rerun-objection/P-1797646921-PIA-Q3AOM.md`](P-1797646921-PIA-Q3AOM.md)
- **Execution ID:** `E-1797647297-PIA-Q3AOM`
- **Execution Branch:** `I-1797646747-hac-timing-red-rerun-objection/P-1797646921-PIA-Q3AOM/E-1797647297-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797646747-hac-timing-red-rerun-objection/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T03:11:57.000Z`
- **Evaluated Commit SHA:** `4020c9e47e7c4fd7b13f5f2c7b84c8d8540d8a44`
- **Base SHA:** `56bb71acf22e705149a3f8257e0ba812a0ebce53`
- **Merge-Base SHA:** `56bb71acf22e705149a3f8257e0ba812a0ebce53`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1986.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.50`             | `0.33`            | `8.17`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.00`            | `10.20`           | `1.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `44.12`            | `41.20`           | `2.92`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `44.12`            | `41.20`           | `2.92`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|8.50 - 0.33| = 8.17$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|12.00 - 10.20| = 1.80$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 50.0 + 0.5 \times 3.0 - 0.3 \times 8.50 - 12.00 + 13.18 = 44.12$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 3.0 - 0.3 \times 0.33 - 10.20 = 41.20$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 3.0 - 0.3 \times 0.33 - 10.20 = 41.20$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.92$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.0` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797646921-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 1.80$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `50.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/review/ci_noise_objection_rerun.py`
- `apps/sandbox-executor/tests/flow/review/test_ci_cancel_not_finding.py`
- `apps/sandbox-executor/tests/flow/review/test_ci_noise_cancel_routing.py`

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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
