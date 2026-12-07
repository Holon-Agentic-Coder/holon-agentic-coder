# Plan Calibration Report: P-1796628774-ANA-G4N

- **Plan Reference:** [`plans/I-1796628310-hac-align-prettier-version/P-1796628774-ANA-G4N.md`](P-1796628774-ANA-G4N.md)
- **Execution ID:** `E-1796629017-ANA-G4N`
- **Execution Branch:** `I-1796628310-hac-align-prettier-version/P-1796628774-ANA-G4N/E-1796629017-ANA-G4N/_`
- **Intent Branch:** `I-1796628310-hac-align-prettier-version/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T08:10:45.000Z`
- **Evaluated Commit SHA:** `309c56ce3097489a582b6d16bed1f45039e174ff`
- **Base SHA:** `85164a0880bc5de416f0a58ee86b0ca848c88baf`
- **Merge-Base SHA:** `85164a0880bc5de416f0a58ee86b0ca848c88baf`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `85164a0880bc5de416f0a58ee86b0ca848c88baf` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.87`             | `1.00`            | `0.13`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.09`             | `0.54`            | `3.55`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `62.89`            | `63.94`           | `1.05`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `62.89`            | `63.94`           | `1.05`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.87 - 1.00| = 0.13$
- **Entropy Error:** $|4.09 - 0.54| = 3.55$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.87 \times 75.0 + 0.5 \times 2.0 - 0.3 \times 4.09 - 14.00 + 11.87 = 62.89$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 2.0 - 0.3 \times 0.54 - 11.90 = 63.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 2.0 - 0.3 \times 0.54 - 11.90 = 63.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.05$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.7` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796628774-ANA-G4N` executed with minimal error ($p\_success\_error = 0.13$, $cost\_error = 2.10$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 1 docstring(s) and removed 2
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 1
- Removed comments (not '# why:'): 2
