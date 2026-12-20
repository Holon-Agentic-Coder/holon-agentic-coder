# Plan Calibration Report: P-1797722648-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797719336-stage-4-halts-on-a-find-ci-run/P-1797722648-PIA-Q3AOM.md`](P-1797722648-PIA-Q3AOM.md)
- **Execution ID:** `E-1797723023-PIA-Q3AOM`
- **Execution Branch:** `I-1797719336-stage-4-halts-on-a-find-ci-run/P-1797722648-PIA-Q3AOM/E-1797723023-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797719336-stage-4-halts-on-a-find-ci-run/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-20T00:34:38.000Z`
- **Evaluated Commit SHA:** `5ffba80d35e9cb0917035c82f7cc6c253eb1e993`
- **Base SHA:** `5232713ee880698ddc16894863af3b96d85e499a`
- **Merge-Base SHA:** `5232713ee880698ddc16894863af3b96d85e499a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1868.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `9.40`             | `0.93`            | `8.47`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `34.00`            | `28.90`           | `5.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `30.96`            | `45.57`           | `14.61`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `30.96`            | `45.57`           | `14.61`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|9.40 - 0.93| = 8.47$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|34.00 - 28.90| = 5.10$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 72.0 + 0.5 \times 5.5 - 0.3 \times 9.40 - 34.00 + 8.88 = 30.96$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 5.5 - 0.3 \times 0.93 - 28.90 = 45.57$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 5.5 - 0.3 \times 0.93 - 28.90 = 45.57$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +14.61$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.0` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797722648-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 5.10$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
