# Plan Calibration Report: P-1797212849-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797212741-hac-0llm-conflict-union/P-1797212849-PIA-Q3AOM.md`](P-1797212849-PIA-Q3AOM.md)
- **Execution ID:** `E-1797213246-PIA-Q3AOM`
- **Execution Branch:** `I-1797212741-hac-0llm-conflict-union/P-1797212849-PIA-Q3AOM/E-1797213246-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797212741-hac-0llm-conflict-union/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-14T03:05:32.000Z`
- **Evaluated Commit SHA:** `e9bdb6f3802458b14d35def65ecd1769ee6950b5`
- **Base SHA:** `c2c2450a741ac18b3a494cc249a595055548fd15`
- **Merge-Base SHA:** `c2c2450a741ac18b3a494cc249a595055548fd15`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1145.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.76`             | `1.00`            | `0.24`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.40`             | `0.94`            | `5.46`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `49.05`            | `61.82`           | `12.77`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `49.05`            | `61.82`           | `12.77`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.76 - 1.00| = 0.24$
- **Entropy Error:** $|6.40 - 0.94| = 5.46$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.76 \times 72.0 + 0.5 \times 4.0 - 0.3 \times 6.40 - 14.00 + 8.25 = 49.05$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 4.0 - 0.3 \times 0.94 - 11.90 = 61.82$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 4.0 - 0.3 \times 0.94 - 11.90 = 61.82$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +12.77$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.0` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797212849-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.24$, $cost\_error = 2.10$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
