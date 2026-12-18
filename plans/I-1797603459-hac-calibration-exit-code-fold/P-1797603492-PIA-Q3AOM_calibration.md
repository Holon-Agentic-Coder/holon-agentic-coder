# Plan Calibration Report: P-1797603492-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797603459-hac-calibration-exit-code-fold/P-1797603492-PIA-Q3AOM.md`](P-1797603492-PIA-Q3AOM.md)
- **Execution ID:** `E-1797603722-PIA-Q3AOM`
- **Execution Branch:** `I-1797603459-hac-calibration-exit-code-fold/P-1797603492-PIA-Q3AOM/E-1797603722-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797603459-hac-calibration-exit-code-fold/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T14:50:06.000Z`
- **Evaluated Commit SHA:** `0a7d70c0c1eeb95ca9bc8add18be4bc107a8fbd5`
- **Base SHA:** `866cae9d5bffd098d70da579284de3a61aa9c2b0`
- **Merge-Base SHA:** `866cae9d5bffd098d70da579284de3a61aa9c2b0`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `866cae9d5bffd098d70da579284de3a61aa9c2b0` with the target
  branch)
- **Execution Duration:** `1135.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.40`             | `0.35`            | `4.05`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `10.00`            | `10.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.00`             | `5.95`            | `1.05`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `10.49`            | `4.94`            | `5.55`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `10.49`            | `4.94`            | `5.55`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|4.40 - 0.35| = 4.05$
- **Impact Error:** $|10.00 - 10.00| = 0.00$
- **Cost Error:** $|7.00 - 5.95| = 1.05$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 10.0 + 0.5 \times 2.0 - 0.3 \times 4.40 - 7.00 + 8.81 = 10.49$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 10.0 + 0.5 \times 2.0 - 0.3 \times 0.35 - 5.95 = 4.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 10.0 + 0.5 \times 2.0 - 0.3 \times 0.35 - 5.95 = 4.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.55$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.0` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797603492-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.05$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `100.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- none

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
