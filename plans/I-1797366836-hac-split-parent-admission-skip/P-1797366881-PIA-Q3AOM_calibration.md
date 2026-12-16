# Plan Calibration Report: P-1797366881-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797366836-hac-split-parent-admission-skip/P-1797366881-PIA-Q3AOM.md`](P-1797366881-PIA-Q3AOM.md)
- **Execution ID:** `E-1797367299-PIA-Q3AOM`
- **Execution Branch:** `I-1797366836-hac-split-parent-admission-skip/P-1797366881-PIA-Q3AOM/E-1797367299-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797366836-hac-split-parent-admission-skip/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-15T22:58:48.000Z`
- **Evaluated Commit SHA:** `eb6aeac68d01ca54160adb629ef284e7d74f1b2a`
- **Base SHA:** `557f8b45ba984cd4056d46dafc5b7b0caea6f595`
- **Merge-Base SHA:** `557f8b45ba984cd4056d46dafc5b7b0caea6f595`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1036.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.75`             | `1.00`            | `0.25`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.50`             | `0.28`            | `5.22`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `25.00`            | `25.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `60.96`            | `82.12`           | `21.16`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `60.96`            | `82.12`           | `21.16`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.75 - 1.00| = 0.25$
- **Entropy Error:** $|5.50 - 0.28| = 5.22$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|25.00 - 25.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.75 \times 85.0 + 0.5 \times 25.0 - 0.3 \times 5.50 - 18.00 + 4.36 = 60.96$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 25.0 - 0.3 \times 0.28 - 15.30 = 82.12$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 25.0 - 0.3 \times 0.28 - 15.30 = 82.12$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +21.16$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.8` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797366881-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.25$, $cost\_error = 2.70$). The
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
- **Review iterations:** `1` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
