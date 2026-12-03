# Plan Calibration Report: P-1796311500-ANA-G4N

- **Plan Reference:** [`plans/I-1796311478-hac-break-flow-stage-sccs/P-1796311500-ANA-G4N.md`](P-1796311500-ANA-G4N.md)
- **Execution ID:** `E-1796311845-ANA-G4N`
- **Execution Branch:** `I-1796311478-hac-break-flow-stage-sccs/P-1796311500-ANA-G4N/E-1796311845-ANA-G4N/_`
- **Intent Branch:** `I-1796311478-hac-break-flow-stage-sccs/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T18:21:12.000Z`
- **Evaluated Commit SHA:** `5b2c7d0b06fd0d6e302fd7b6415ff61e69988736`
- **Base SHA:** `a2db73ae53cf9928acb3b4269197cc306173b45a`
- **Merge-Base SHA:** `a2db73ae53cf9928acb3b4269197cc306173b45a`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `a2db73ae53cf9928acb3b4269197cc306173b45a` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.80`             | `1.04`            | `4.76`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.50`             | `8.07`            | `1.43`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.09`            | `71.87`           | `13.78`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `58.09`            | `71.87`           | `13.78`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|5.80 - 1.04| = 4.76$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|9.50 - 8.07| = 1.43$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 78.0 + 0.5 \times 4.5 - 0.3 \times 5.80 - 9.50 = 58.09$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 4.5 - 0.3 \times 1.04 - 8.07 = 71.87$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 4.5 - 0.3 \times 1.04 - 8.07 = 71.87$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +13.78$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.3` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796311500-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.43$). The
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

- **Full reviews:** `6`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `4`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 2 docstring(s) and removed 2
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 2
- Removed comments (not '# why:'): 2
