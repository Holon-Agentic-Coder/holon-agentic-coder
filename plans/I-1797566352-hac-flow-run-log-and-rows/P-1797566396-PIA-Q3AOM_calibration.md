# Plan Calibration Report: P-1797566396-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797566352-hac-flow-run-log-and-rows/P-1797566396-PIA-Q3AOM.md`](P-1797566396-PIA-Q3AOM.md)
- **Execution ID:** `E-1797566896-PIA-Q3AOM`
- **Execution Branch:** `I-1797566352-hac-flow-run-log-and-rows/P-1797566396-PIA-Q3AOM/E-1797566896-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797566352-hac-flow-run-log-and-rows/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T05:39:15.000Z`
- **Evaluated Commit SHA:** `8c9e955001a46cc1b8227ae4dd330de3f9484501`
- **Base SHA:** `95bf12575432602c8ca73154cfd45a284a6211f4`
- **Merge-Base SHA:** `95bf12575432602c8ca73154cfd45a284a6211f4`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `95bf12575432602c8ca73154cfd45a284a6211f4` with the target
  branch)
- **Execution Duration:** `2978.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `13.50`            | `1.62`            | `11.88`                               | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `25.00`            | `21.25`           | `3.75`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `30.00`            | `30.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `46.83`            | `55.26`           | `8.43`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `46.83`            | `55.26`           | `8.43`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|13.50 - 1.62| = 11.88$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|25.00 - 21.25| = 3.75$
- **Learning Value Error:** $|30.00 - 30.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 62.0 + 0.5 \times 30.0 - 0.3 \times 13.50 - 25.00 + 6.32 = 46.83$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 30.0 - 0.3 \times 1.62 - 21.25 = 55.26$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 30.0 - 0.3 \times 1.62 - 21.25 = 55.26$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.43$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.3` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797566396-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 3.75$). The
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
