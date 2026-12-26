# Plan Calibration Report: P-1798290544-ANA-G4N

- **Plan Reference:** [`plans/I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N.md`](P-1798290544-ANA-G4N.md)
- **Execution ID:** `E-1798291935-ANA-G4N`
- **Execution Branch:** `I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N/E-1798291935-ANA-G4N/_`
- **Intent Branch:** `I-1798290487-hac-streamed-fixes-kept/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T19:41:50.000Z`
- **Evaluated Commit SHA:** `04a33f4b33eade03ed6ed79b12c31b396456d0b8`
- **Base SHA:** `33129b1bf5092fbd397c27296a005b1f4875b0d0`
- **Merge-Base SHA:** `33129b1bf5092fbd397c27296a005b1f4875b0d0`
- **Merged Commits:** `4`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `116,686`
- **Execution Duration:** `293.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.94`             | `1.00`            | `0.06`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.70`             | `3.04`            | `1.34`                                | Moderate        | Underestimated Risk     |
| **Impact**                                         | `92.00`            | `92.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `4.50`             | `3.82`            | `0.68`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.30`             | `1.30`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `105.08`           | `87.92`           | `17.16`                               | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `105.08`           | `87.92`           | `17.16`                               | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.94 - 1.00| = 0.06$
- **Entropy Error:** $|1.70 - 3.04| = 1.34$
- **Impact Error:** $|92.00 - 92.00| = 0.00$
- **Cost Error:** $|4.50 - 3.82| = 0.68$
- **Learning Value Error:** $|1.30 - 1.30| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.94 \times 92.0 + 0.5 \times 1.3 - 0.3 \times 1.70 - 4.50 + 22.96 = 105.08$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 92.0 + 0.5 \times 1.3 - 0.3 \times 3.04 - 3.82 = 87.92$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 92.0 + 0.5 \times 1.3 - 0.3 \times 3.04 - 3.82 = 87.92$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -17.16$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (18 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798290544-ANA-G4N` executed with minimal error ($p\_success\_error = 0.06$, $cost\_error = 0.68$). The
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

- **Full reviews:** `4`
- **Scoped reviews:** `6`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `3`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 24 changed file(s).

- Changed files checked: 24
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
