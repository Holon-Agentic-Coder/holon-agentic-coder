# Plan Calibration Report: P-1797565565-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797562415-hac-broad-except-logged-b4/P-1797565565-PIA-Q3AOM.md`](P-1797565565-PIA-Q3AOM.md)
- **Execution ID:** `E-1797566471-PIA-Q3AOM`
- **Execution Branch:** `I-1797562415-hac-broad-except-logged-b4/P-1797565565-PIA-Q3AOM/E-1797566471-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797562415-hac-broad-except-logged-b4/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T04:50:12.000Z`
- **Evaluated Commit SHA:** `ac8e59297ff85cf10247e1779fb018479f6cd418`
- **Base SHA:** `8a7a4baac72ea2fe65922725d898f0d4dd826b43`
- **Merge-Base SHA:** `8a7a4baac72ea2fe65922725d898f0d4dd826b43`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `8a7a4baac72ea2fe65922725d898f0d4dd826b43` with the target
  branch)
- **Execution Duration:** `2437.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `13.00`            | `0.69`            | `12.31`                               | Moderate        | Overestimated Risk         |
| **Impact**                                         | `38.00`            | `38.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `29.75`            | `32.39`           | `2.64`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `29.75`            | `32.39`           | `2.64`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|13.00 - 0.69| = 12.31$
- **Impact Error:** $|38.00 - 38.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 38.0 + 0.5 \times 4.5 - 0.3 \times 13.00 - 9.00 + 6.96 = 29.75$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 38.0 + 0.5 \times 4.5 - 0.3 \times 0.69 - 7.65 = 32.39$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 38.0 + 0.5 \times 4.5 - 0.3 \times 0.69 - 7.65 = 32.39$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.64$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.2` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797565565-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 1.35$). The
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
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
