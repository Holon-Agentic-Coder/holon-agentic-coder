# Plan Calibration Report: P-1797781928-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797781676-hac-touch-set-rollback-ledger/P-1797781928-ANA-G4N.md`](P-1797781928-ANA-G4N.md)
- **Execution ID:** `E-1797782179-ANA-G4N`
- **Execution Branch:** `I-1797781676-hac-touch-set-rollback-ledger/P-1797781928-ANA-G4N/E-1797782179-ANA-G4N/_`
- **Intent Branch:** `I-1797781676-hac-touch-set-rollback-ledger/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T16:55:45.000Z`
- **Evaluated Commit SHA:** `164021469e96ded89257a0c88964b34e2c2e2a5a`
- **Base SHA:** `a94ec00150b93487149816d5dc2074aad3c8e8d6`
- **Merge-Base SHA:** `a94ec00150b93487149816d5dc2074aad3c8e8d6`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `144,444`
- **Execution Duration:** `1801.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.89`             | `1.00`            | `0.11`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `3.20`             | `0.65`            | `2.55`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `22.00`            | `22.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `2.50`             | `2.12`            | `0.38`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `27.72`            | `20.69`           | `7.03`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `27.72`            | `20.69`           | `7.03`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.89 - 1.00| = 0.11$
- **Entropy Error:** $|3.20 - 0.65| = 2.55$
- **Impact Error:** $|22.00 - 22.00| = 0.00$
- **Cost Error:** $|2.50 - 2.12| = 0.38$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.89 \times 22.0 + 0.5 \times 2.0 - 0.3 \times 3.20 - 2.50 + 10.60 = 27.72$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 22.0 + 0.5 \times 2.0 - 0.3 \times 0.65 - 2.12 = 20.69$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 22.0 + 0.5 \times 2.0 - 0.3 \times 0.65 - 2.12 = 20.69$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -7.03$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.0` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797781928-ANA-G4N` executed with minimal error ($p\_success\_error = 0.11$, $cost\_error = 0.38$). The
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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
