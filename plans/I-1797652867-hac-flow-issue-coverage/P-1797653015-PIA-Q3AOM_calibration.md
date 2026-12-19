# Plan Calibration Report: P-1797653015-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797652867-hac-flow-issue-coverage/P-1797653015-PIA-Q3AOM.md`](P-1797653015-PIA-Q3AOM.md)
- **Execution ID:** `E-1797653612-PIA-Q3AOM`
- **Execution Branch:** `I-1797652867-hac-flow-issue-coverage/P-1797653015-PIA-Q3AOM/E-1797653612-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797652867-hac-flow-issue-coverage/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T04:56:00.000Z`
- **Evaluated Commit SHA:** `a1ecae758fb55d8e911a9076d3e87e3278641da7`
- **Base SHA:** `1b7ff4a492bcc836c152ff3858e2d26bec41a662`
- **Merge-Base SHA:** `1b7ff4a492bcc836c152ff3858e2d26bec41a662`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1403.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.60`             | `0.57`            | `5.03`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `70.00`            | `70.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `12.00`            | `12.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `59.78`            | `60.53`           | `0.75`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `59.78`            | `60.53`           | `0.75`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|5.60 - 0.57| = 5.03$
- **Impact Error:** $|70.00 - 70.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|12.00 - 12.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 70.0 + 0.5 \times 12.0 - 0.3 \times 5.60 - 18.00 + 13.26 = 59.78$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 70.0 + 0.5 \times 12.0 - 0.3 \times 0.57 - 15.30 = 60.53$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 70.0 + 0.5 \times 12.0 - 0.3 \times 0.57 - 15.30 = 60.53$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.75$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.8` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797653015-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.70$). The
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
