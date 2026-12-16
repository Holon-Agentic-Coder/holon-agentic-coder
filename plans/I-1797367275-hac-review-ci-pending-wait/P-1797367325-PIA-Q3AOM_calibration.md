# Plan Calibration Report: P-1797367325-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797367275-hac-review-ci-pending-wait/P-1797367325-PIA-Q3AOM.md`](P-1797367325-PIA-Q3AOM.md)
- **Execution ID:** `E-1797374710-PIA-Q3AOM`
- **Execution Branch:** `I-1797367275-hac-review-ci-pending-wait/P-1797367325-PIA-Q3AOM/E-1797374710-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797367275-hac-review-ci-pending-wait/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-16T00:48:50.000Z`
- **Evaluated Commit SHA:** `f27ad965f50255b91ee09d4c2efeae80bb9dbbdd`
- **Base SHA:** `310f1a657fe8e2c3b81246d7bb9ed92227aaa14d`
- **Merge-Base SHA:** `310f1a657fe8e2c3b81246d7bb9ed92227aaa14d`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `4336.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.80`             | `1.00`            | `0.20`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `10.50`            | `0.74`            | `9.76`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `33.21`            | `46.48`           | `13.27`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `33.21`            | `46.48`           | `13.27`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.80 - 1.00| = 0.20$
- **Entropy Error:** $|10.50 - 0.74| = 9.76$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.80 \times 60.0 + 0.5 \times 4.0 - 0.3 \times 10.50 - 18.00 + 4.36 = 33.21$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 4.0 - 0.3 \times 0.74 - 15.30 = 46.48$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 4.0 - 0.3 \times 0.74 - 15.30 = 46.48$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +13.27$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.4` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797367325-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.20$, $cost\_error = 2.70$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
