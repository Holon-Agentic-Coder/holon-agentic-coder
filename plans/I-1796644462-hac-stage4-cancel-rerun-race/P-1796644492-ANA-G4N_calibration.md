# Plan Calibration Report: P-1796644492-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796644462-hac-stage4-cancel-rerun-race/P-1796644492-ANA-G4N.md`](P-1796644492-ANA-G4N.md)
- **Execution ID:** `E-1796644818-ANA-G4N`
- **Execution Branch:** `I-1796644462-hac-stage4-cancel-rerun-race/P-1796644492-ANA-G4N/E-1796644818-ANA-G4N/_`
- **Intent Branch:** `I-1796644462-hac-stage4-cancel-rerun-race/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T13:05:56.000Z`
- **Evaluated Commit SHA:** `3f2623c53bba8f7bfb2f8c2361e6e5707efc2eb1`
- **Base SHA:** `7bcbeb3686e78274f4f26ec4ec54abfb6ea9c777`
- **Merge-Base SHA:** `7bcbeb3686e78274f4f26ec4ec54abfb6ea9c777`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `144,993`
- **Execution Duration:** `1193.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.20`             | `0.86`            | `4.34`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `72.44`            | `78.74`           | `6.30`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `72.44`            | `78.74`           | `6.30`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|5.20 - 0.86| = 4.34$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 90.0 + 0.5 \times 3.5 - 0.3 \times 5.20 - 15.00 + 9.84 = 72.44$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 3.5 - 0.3 \times 0.86 - 12.75 = 78.74$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 3.5 - 0.3 \times 0.86 - 12.75 = 78.74$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +6.30$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.7` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796644492-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.25$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
