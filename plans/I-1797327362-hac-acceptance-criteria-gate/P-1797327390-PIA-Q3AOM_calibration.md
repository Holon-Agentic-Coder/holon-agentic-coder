# Plan Calibration Report: P-1797327390-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797327362-hac-acceptance-criteria-gate/P-1797327390-PIA-Q3AOM.md`](P-1797327390-PIA-Q3AOM.md)
- **Execution ID:** `E-1797341935-PIA-Q3AOM`
- **Execution Branch:** `I-1797327362-hac-acceptance-criteria-gate/P-1797327390-PIA-Q3AOM/E-1797341935-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797327362-hac-acceptance-criteria-gate/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-15T14:50:24.000Z`
- **Evaluated Commit SHA:** `8297aea9b15fbcca0298d90ca3a2b78eeb173efb`
- **Base SHA:** `4f1b1e3dc95b7e3b95df1698e13f0330de0b7a30`
- **Merge-Base SHA:** `4f1b1e3dc95b7e3b95df1698e13f0330de0b7a30`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1545.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.40`             | `0.84`            | `4.56`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `50.02`            | `58.45`           | `8.44`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `50.02`            | `58.45`           | `8.44`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|5.40 - 0.84| = 4.56$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 72.0 + 0.5 \times 4.0 - 0.3 \times 5.40 - 18.00 + 4.27 = 50.02$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 4.0 - 0.3 \times 0.84 - 15.30 = 58.45$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 4.0 - 0.3 \times 0.84 - 15.30 = 58.45$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.44$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.7` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797327390-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 2.70$). The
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
- **Review iterations:** `2` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
