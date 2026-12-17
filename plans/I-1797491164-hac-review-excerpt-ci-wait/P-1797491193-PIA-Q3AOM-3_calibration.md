# Plan Calibration Report: P-1797491193-PIA-Q3AOM-3

- **Plan Reference:**
  [`plans/I-1797491164-hac-review-excerpt-ci-wait/P-1797491193-PIA-Q3AOM-3.md`](P-1797491193-PIA-Q3AOM-3.md)
- **Execution ID:** `E-1797491672-PIA-Q3AOM`
- **Execution Branch:** `I-1797491164-hac-review-excerpt-ci-wait/P-1797491193-PIA-Q3AOM-3/E-1797491672-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797491164-hac-review-excerpt-ci-wait/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T08:16:45.000Z`
- **Evaluated Commit SHA:** `52c743686b089b223e0d9ffac8734e6e8fc90c6b`
- **Base SHA:** `7455d30100d26770313ee050bcd2d5617991b555`
- **Merge-Base SHA:** `7455d30100d26770313ee050bcd2d5617991b555`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1911.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.40`             | `1.06`            | `5.34`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `34.00`            | `34.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `17.00`            | `14.45`           | `2.55`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `20.93`            | `20.98`           | `0.05`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `20.93`            | `20.98`           | `0.05`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|6.40 - 1.06| = 5.34$
- **Impact Error:** $|34.00 - 34.00| = 0.00$
- **Cost Error:** $|17.00 - 14.45| = 2.55$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 34.0 + 0.5 \times 3.5 - 0.3 \times 6.40 - 17.00 + 8.18 = 20.93$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 34.0 + 0.5 \times 3.5 - 0.3 \times 1.06 - 14.45 = 20.98$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 34.0 + 0.5 \times 3.5 - 0.3 \times 1.06 - 14.45 = 20.98$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.05$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.4` (8 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797491193-PIA-Q3AOM-3` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 2.55$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `87.5%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json`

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
comment(s) across 13 changed file(s).

- Changed files checked: 13
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
