# Plan Calibration Report: P-1797196895-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797196854-hac-calibration-proportional-ev/P-1797196895-PIA-Q3AOM.md`](P-1797196895-PIA-Q3AOM.md)
- **Execution ID:** `E-1797197387-PIA-Q3AOM`
- **Execution Branch:** `I-1797196854-hac-calibration-proportional-ev/P-1797196895-PIA-Q3AOM/E-1797197387-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797196854-hac-calibration-proportional-ev/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-13T22:45:19.000Z`
- **Evaluated Commit SHA:** `b6d7487d4062903adb7242a316c11616aa80f003`
- **Base SHA:** `2e47aae9889e02899e6e33b39febefd6d70dfc19`
- **Merge-Base SHA:** `b20be12b12ad9057a7b0dab5ebde46c38095210d`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `b20be12b12ad9057a7b0dab5ebde46c38095210d` with the target
  branch)
- **Execution Duration:** `1580.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `14.70`            | `1.82`            | `12.88`                               | Moderate        | Overestimated Risk      |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `5.80`             | `4.93`            | `0.87`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `8.70`             | `8.70`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `61.46`            | `60.87`           | `0.59`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `61.46`            | `60.87`           | `0.59`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|14.70 - 1.82| = 12.88$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|5.80 - 4.93| = 0.87$
- **Learning Value Error:** $|8.70 - 8.70| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 62.0 + 0.5 \times 8.7 - 0.3 \times 14.70 - 5.80 + 14.62 = 61.46$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 8.7 - 0.3 \times 1.82 - 4.93 = 60.87$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 8.7 - 0.3 \times 1.82 - 4.93 = 60.87$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.59$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.9` (12 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797196895-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 0.87$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `92.3%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/stages/plan_support.py`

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
comment(s) across 17 changed file(s).

- Changed files checked: 17
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
