# Plan Calibration Report: P-1797774041-ANA-G4N

- **Plan Reference:** [`plans/I-1797773899-hac-ledger-intent-dedupe/P-1797774041-ANA-G4N.md`](P-1797774041-ANA-G4N.md)
- **Execution ID:** `E-1797774232-ANA-G4N`
- **Execution Branch:** `I-1797773899-hac-ledger-intent-dedupe/P-1797774041-ANA-G4N/E-1797774232-ANA-G4N/_`
- **Intent Branch:** `I-1797773899-hac-ledger-intent-dedupe/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T14:23:37.000Z`
- **Evaluated Commit SHA:** `6952514efd73ed8eb817d21c3c24d320b4554a24`
- **Base SHA:** `7dbca0df736a368241281a1fbecb8a5159325723`
- **Merge-Base SHA:** `7dbca0df736a368241281a1fbecb8a5159325723`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `286,887`
- **Execution Duration:** `1087.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.83`             | `1.00`            | `0.17`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.61`             | `0.42`            | `2.19`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `38.00`            | `38.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.00`            | `8.50`            | `1.50`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `31.71`            | `30.37`           | `1.34`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `31.71`            | `30.37`           | `1.34`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.83 - 1.00| = 0.17$
- **Entropy Error:** $|2.61 - 0.42| = 2.19$
- **Impact Error:** $|38.00 - 38.00| = 0.00$
- **Cost Error:** $|10.00 - 8.50| = 1.50$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.83 \times 38.0 + 0.5 \times 2.0 - 0.3 \times 2.61 - 10.00 + 9.95 = 31.71$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 38.0 + 0.5 \times 2.0 - 0.3 \times 0.42 - 8.50 = 30.37$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 38.0 + 0.5 \times 2.0 - 0.3 \times 0.42 - 8.50 = 30.37$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.34$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.3` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797774041-ANA-G4N` executed with minimal error ($p\_success\_error = 0.17$, $cost\_error = 1.50$). The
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
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
