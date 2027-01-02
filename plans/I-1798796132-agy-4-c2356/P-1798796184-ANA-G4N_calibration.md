# Plan Calibration Report: P-1798796184-ANA-G4N

- **Plan Reference:** [`plans/I-1798796132-agy-4-c2356/P-1798796184-ANA-G4N.md`](P-1798796184-ANA-G4N.md)
- **Execution ID:** `E-1798796430-ANA-G4N`
- **Execution Branch:** `I-1798796132-agy-4-c2356/P-1798796184-ANA-G4N/E-1798796430-ANA-G4N/_`
- **Intent Branch:** `I-1798796132-agy-4-c2356/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-02T15:38:55.000Z`
- **Evaluated Commit SHA:** `4221630fd892ef6da664e9bfa0c80929100e362a`
- **Base SHA:** `38c898ee2617c8272343f948b2b52dc546d0207d`
- **Merge-Base SHA:** `38c898ee2617c8272343f948b2b52dc546d0207d`
- **Merged Commits:** `12`
- **Patch Size Base:** `target_merge_base` (merge-base `38c898ee2617c8272343f948b2b52dc546d0207d` with the target
  branch)
- **Actual Tokens:** `131,692`
- **Execution Duration:** `938.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.60`             | `1.89`            | `6.71`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `60.22`            | `58.78`           | `1.44`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `60.22`            | `58.78`           | `1.44`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|8.60 - 1.89| = 6.71$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 8.60 - 24.00 + 21.87 = 60.22$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 1.89 - 20.40 = 58.78$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 1.89 - 20.40 = 58.78$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.44$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.2` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798796184-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 3.60$). The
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
- **Scoped reviews:** `5`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `5`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `6`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `4` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
