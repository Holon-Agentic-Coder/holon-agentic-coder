# Plan Calibration Report: P-1796661227-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796659404-hac-review-loop-merged-pr-guard/P-1796661227-ANA-G4N.md`](P-1796661227-ANA-G4N.md)
- **Execution ID:** `E-1796661573-ANA-G4N`
- **Execution Branch:** `I-1796659404-hac-review-loop-merged-pr-guard/P-1796661227-ANA-G4N/E-1796661573-ANA-G4N/_`
- **Intent Branch:** `I-1796659404-hac-review-loop-merged-pr-guard/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T19:12:35.000Z`
- **Evaluated Commit SHA:** `de619e83d35a6d46d50d9c90a053af32810ff3da`
- **Base SHA:** `a69839a88fb6196e5473e9504f423b4b687e8c02`
- **Merge-Base SHA:** `a69839a88fb6196e5473e9504f423b4b687e8c02`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `219,077`
- **Execution Duration:** `1540.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.30`             | `1.32`            | `0.98`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.00`            | `10.20`           | `1.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `70.55`            | `76.40`           | `5.86`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `70.55`            | `76.40`           | `5.86`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|2.30 - 1.32| = 0.98$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|12.00 - 10.20| = 1.80$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 2.30 - 12.00 + 9.84 = 70.55$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 1.32 - 10.20 = 76.40$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 1.32 - 10.20 = 76.40$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.86$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.3` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796661227-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 1.80$). The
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

- **Full reviews:** `3`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `3`
- **Pipeline reruns:** `2`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `2`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
