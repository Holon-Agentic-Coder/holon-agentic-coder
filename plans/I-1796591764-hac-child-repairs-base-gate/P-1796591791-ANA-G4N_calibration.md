# Plan Calibration Report: P-1796591791-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796591764-hac-child-repairs-base-gate/P-1796591791-ANA-G4N.md`](P-1796591791-ANA-G4N.md)
- **Execution ID:** `E-1796592058-ANA-G4N`
- **Execution Branch:** `I-1796591764-hac-child-repairs-base-gate/P-1796591791-ANA-G4N/E-1796592058-ANA-G4N/_`
- **Intent Branch:** `I-1796591764-hac-child-repairs-base-gate/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-06T22:18:08.000Z`
- **Evaluated Commit SHA:** `402d9a5bbb6032390309b86354c89115a61db9fc`
- **Base SHA:** `82456afc691512fc1880168399c107c17ccf7590`
- **Merge-Base SHA:** `82456afc691512fc1880168399c107c17ccf7590`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `82456afc691512fc1880168399c107c17ccf7590` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.63`             | `1.02`            | `4.61`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `86.00`            | `86.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `74.26`            | `75.29`           | `1.03`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `74.26`            | `75.29`           | `1.03`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|5.63 - 1.02| = 4.61$
- **Impact Error:** $|86.00 - 86.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 86.0 + 0.5 \times 3.0 - 0.3 \times 5.63 - 14.00 + 11.05 = 74.26$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 86.0 + 0.5 \times 3.0 - 0.3 \times 1.02 - 11.90 = 75.29$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 86.0 + 0.5 \times 3.0 - 0.3 \times 1.02 - 11.90 = 75.29$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.03$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.3` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796591791-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 2.10$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
