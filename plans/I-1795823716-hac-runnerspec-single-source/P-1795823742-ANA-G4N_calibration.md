# Plan Calibration Report: P-1795823742-ANA-G4N

- **Plan Reference:**
  [`plans/I-1795823716-hac-runnerspec-single-source/P-1795823742-ANA-G4N.md`](P-1795823742-ANA-G4N.md)
- **Execution ID:** `E-1796084131-CLA-CF5.2`
- **Execution Branch:** `I-1795823716-hac-runnerspec-single-source/P-1795823742-ANA-G4N/E-1796084131-CLA-CF5.2/_`
- **Intent Branch:** `I-1795823716-hac-runnerspec-single-source/_`
- **Evaluating Agent:** `claude-agent/claude-fable-5-2`
- **Evaluation Timestamp:** `2026-12-01T01:16:49.000Z`
- **Evaluated Commit SHA:** `c9c69a18aea21f28b98eabf505b60345670aede4`
- **Base SHA:** `ec6fa9773545f36b20d0509bde8bb7ff8964d210`
- **Merge-Base SHA:** `ec6fa9773545f36b20d0509bde8bb7ff8964d210`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `ec6fa9773545f36b20d0509bde8bb7ff8964d210` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.70`             | `2.48`            | `4.22`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `16.00`            | `13.60`           | `2.40`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `53.69`            | `69.66`           | `15.97`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `53.69`            | `69.66`           | `15.97`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|6.70 - 2.48| = 4.22$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|16.00 - 13.60| = 2.40$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 82.0 + 0.5 \times 4.0 - 0.3 \times 6.70 - 16.00 = 53.69$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 4.0 - 0.3 \times 2.48 - 13.60 = 69.66$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 4.0 - 0.3 \times 2.48 - 13.60 = 69.66$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +15.97$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `8.1` (15 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1795823742-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.40$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 20 changed file(s).

- Changed files checked: 20
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
