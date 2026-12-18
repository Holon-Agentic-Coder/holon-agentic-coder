# Plan Calibration Report: P-1797606338-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797606306-hac-resolver-turn-failure-text/P-1797606338-PIA-Q3AOM.md`](P-1797606338-PIA-Q3AOM.md)
- **Execution ID:** `E-1797606682-PIA-Q3AOM`
- **Execution Branch:** `I-1797606306-hac-resolver-turn-failure-text/P-1797606338-PIA-Q3AOM/E-1797606682-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797606306-hac-resolver-turn-failure-text/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T15:39:18.000Z`
- **Evaluated Commit SHA:** `7f70c1e525aae06b63a7701b1e811665bcef05a4`
- **Base SHA:** `090ca19db6ad3185a4acf5f575f40f0974a4f8d8`
- **Merge-Base SHA:** `75bd5ee32ee4add45d21be55c7b0857304c203b2`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `75bd5ee32ee4add45d21be55c7b0857304c203b2` with the target
  branch)
- **Execution Duration:** `1151.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.40`             | `0.63`            | `5.77`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `23.00`            | `19.55`           | `3.45`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.20`             | `3.20`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `20.70`            | `21.86`           | `1.16`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `20.70`            | `21.86`           | `1.16`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|6.40 - 0.63| = 5.77$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|23.00 - 19.55| = 3.45$
- **Learning Value Error:** $|3.20 - 3.20| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 40.0 + 0.5 \times 3.2 - 0.3 \times 6.40 - 23.00 + 8.81 = 20.70$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 3.2 - 0.3 \times 0.63 - 19.55 = 21.86$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 3.2 - 0.3 \times 0.63 - 19.55 = 21.86$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.16$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.0` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797606338-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 3.45$). The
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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
