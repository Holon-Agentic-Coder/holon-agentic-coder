# Plan Calibration Report: P-1796600004-ANA-G4N

- **Plan Reference:** [`plans/I-1796599978-hac-split-test-children/P-1796600004-ANA-G4N.md`](P-1796600004-ANA-G4N.md)
- **Execution ID:** `E-1796600189-ANA-G4N`
- **Execution Branch:** `I-1796599978-hac-split-test-children/P-1796600004-ANA-G4N/E-1796600189-ANA-G4N/_`
- **Intent Branch:** `I-1796599978-hac-split-test-children/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-06T23:57:21.000Z`
- **Evaluated Commit SHA:** `05b92125594ebfbb9331366592674415def4dcab`
- **Base SHA:** `5b23fe1eb3c5fe1babfc0febc44310408053ac13`
- **Merge-Base SHA:** `5b23fe1eb3c5fe1babfc0febc44310408053ac13`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.96`             | `1.00`            | `0.04`                                | High (≤ 0.05)   | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.85`             | `0.96`            | `0.89`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.00`             | `1.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `91.19`            | `83.41`           | `7.78`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `91.19`            | `83.41`           | `7.78`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.96 - 1.00| = 0.04$
- **Entropy Error:** $|1.85 - 0.96| = 0.89$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|1.00 - 1.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.96 \times 90.0 + 0.5 \times 1.0 - 0.3 \times 1.85 - 8.00 + 12.84 = 91.19$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 1.0 - 0.3 \times 0.96 - 6.80 = 83.41$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 1.0 - 0.3 \times 0.96 - 6.80 = 83.41$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -7.78$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.1` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796600004-ANA-G4N` executed with minimal error ($p\_success\_error = 0.04$, $cost\_error = 1.20$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
