# Plan Calibration Report: P-1797612236-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797612082-hac-git-path-terminators/P-1797612236-PIA-Q3AOM.md`](P-1797612236-PIA-Q3AOM.md)
- **Execution ID:** `E-1797612709-PIA-Q3AOM`
- **Execution Branch:** `I-1797612082-hac-git-path-terminators/P-1797612236-PIA-Q3AOM/E-1797612709-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797612082-hac-git-path-terminators/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T17:51:21.000Z`
- **Evaluated Commit SHA:** `c05c2763d899fb49e8da45cd1379d00a5c798946`
- **Base SHA:** `09aff280adfdf15aee01828a656a21efb8c8aa2f`
- **Merge-Base SHA:** `5f2d5a17212e5c9176c5d601f9eb52ed0e371c31`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `5f2d5a17212e5c9176c5d601f9eb52ed0e371c31` with the target
  branch)
- **Execution Duration:** `1461.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.50`             | `0.31`            | `4.19`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `12.00`            | `12.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `34.52`            | `35.61`           | `1.09`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `34.52`            | `35.61`           | `1.09`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|4.50 - 0.31| = 4.19$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|12.00 - 12.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 45.0 + 0.5 \times 12.0 - 0.3 \times 4.50 - 18.00 + 9.16 = 34.52$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 12.0 - 0.3 \times 0.31 - 15.30 = 35.61$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 12.0 - 0.3 \times 0.31 - 15.30 = 35.61$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.09$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797612236-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.70$). The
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
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
