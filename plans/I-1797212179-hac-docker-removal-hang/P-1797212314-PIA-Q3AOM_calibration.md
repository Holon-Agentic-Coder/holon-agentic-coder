# Plan Calibration Report: P-1797212314-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797212179-hac-docker-removal-hang/P-1797212314-PIA-Q3AOM.md`](P-1797212314-PIA-Q3AOM.md)
- **Execution ID:** `E-1797212895-PIA-Q3AOM`
- **Execution Branch:** `I-1797212179-hac-docker-removal-hang/P-1797212314-PIA-Q3AOM/E-1797212895-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797212179-hac-docker-removal-hang/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-14T03:30:22.000Z`
- **Evaluated Commit SHA:** `8bc8d4ad55f1a05189570c5ff5354704e85b66ad`
- **Base SHA:** `b2320541874a2b12a9a4ba1b5b703bf58e628416`
- **Merge-Base SHA:** `b2320541874a2b12a9a4ba1b5b703bf58e628416`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1414.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.50`             | `0.99`            | `5.51`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `46.00`            | `39.10`           | `6.90`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `28.55`            | `37.85`           | `9.30`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `28.55`            | `37.85`           | `9.30`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|6.50 - 0.99| = 5.51$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|46.00 - 39.10| = 6.90$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 6.50 - 46.00 + 8.25 = 28.55$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 0.99 - 39.10 = 37.85$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 0.99 - 39.10 = 37.85$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.30$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.2` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797212314-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 6.90$). The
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
