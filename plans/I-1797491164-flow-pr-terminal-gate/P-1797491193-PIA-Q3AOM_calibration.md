# Plan Calibration Report: P-1797491193-PIA-Q3AOM

- **Plan Reference:** [`plans/I-1797491164-flow-pr-terminal-gate/P-1797491193-PIA-Q3AOM.md`](P-1797491193-PIA-Q3AOM.md)
- **Execution ID:** `E-1797491849-PIA-Q3AOM`
- **Execution Branch:** `I-1797491164-flow-pr-terminal-gate/P-1797491193-PIA-Q3AOM/E-1797491849-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797491164-flow-pr-terminal-gate/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T08:15:17.000Z`
- **Evaluated Commit SHA:** `0ded574c0718e9bae06128d12db5a97981585720`
- **Base SHA:** `d90c2c9f652d6672dde69375d4118635a5f3be4d`
- **Merge-Base SHA:** `d90c2c9f652d6672dde69375d4118635a5f3be4d`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1679.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.20`             | `1.89`            | `5.31`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `19.50`            | `16.57`           | `2.93`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `47.81`            | `57.11`           | `9.30`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `47.81`            | `57.11`           | `9.30`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|7.20 - 1.89| = 5.31$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|19.50 - 16.57| = 2.93$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 72.0 + 0.5 \times 4.5 - 0.3 \times 7.20 - 19.50 + 8.18 = 47.81$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 4.5 - 0.3 \times 1.89 - 16.57 = 57.11$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 4.5 - 0.3 \times 1.89 - 16.57 = 57.11$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.30$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.2` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797491193-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 2.93$). The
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
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
