# Plan Calibration Report: P-1797327258-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797327228-hac-self-explaining-js-html/P-1797327258-PIA-Q3AOM.md`](P-1797327258-PIA-Q3AOM.md)
- **Execution ID:** `E-1797327439-PIA-Q3AOM`
- **Execution Branch:** `I-1797327228-hac-self-explaining-js-html/P-1797327258-PIA-Q3AOM/E-1797327439-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797327228-hac-self-explaining-js-html/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-15T11:30:19.000Z`
- **Evaluated Commit SHA:** `3588fb1b9607739a32526adc77a058dc0fb636fe`
- **Base SHA:** `28c3b6f8f443c33f8a5d325f41f598ee0316361c`
- **Merge-Base SHA:** `28c3b6f8f443c33f8a5d325f41f598ee0316361c`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `741.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.83`             | `1.00`            | `0.17`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.20`             | `0.35`            | `3.85`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `32.91`            | `41.84`           | `8.93`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `32.91`            | `41.84`           | `8.93`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.83 - 1.00| = 0.17$
- **Entropy Error:** $|4.20 - 0.35| = 3.85$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.83 \times 55.0 + 0.5 \times 4.5 - 0.3 \times 4.20 - 18.00 + 4.27 = 32.91$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 4.5 - 0.3 \times 0.35 - 15.30 = 41.84$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 4.5 - 0.3 \times 0.35 - 15.30 = 41.84$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.93$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.0` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797327258-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.17$, $cost\_error = 2.70$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `66.7%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `scripts/check_self_explaining.py`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `3`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `6` of cap `8`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
