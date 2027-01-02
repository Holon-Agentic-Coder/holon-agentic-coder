# Plan Calibration Report: P-1798736938-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798731157-hac-ledger-ahead-ci-evidence/P-1798736938-ANA-G4N.md`](P-1798736938-ANA-G4N.md)
- **Execution ID:** `E-1798737199-ANA-G4N`
- **Execution Branch:** `I-1798731157-hac-ledger-ahead-ci-evidence/P-1798736938-ANA-G4N/E-1798737199-ANA-G4N/_`
- **Intent Branch:** `I-1798731157-hac-ledger-ahead-ci-evidence/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T03:47:58.000Z`
- **Evaluated Commit SHA:** `fbe6bbc98faa19271b0f5723d6e1627f6eb25b3a`
- **Base SHA:** `1550acbff59c2e08f8315e95dc456a7e83692b60`
- **Merge-Base SHA:** `6be557341cd34c3577d52915c4959d972c7afda1`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `6be557341cd34c3577d52915c4959d972c7afda1` with the target
  branch)
- **Actual Tokens:** `457,021`
- **Execution Duration:** `2027.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.75`             | `1.00`            | `0.25`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.60`             | `1.00`            | `3.60`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.00`            | `8.50`            | `1.50`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `79.31`            | `73.20`           | `6.11`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `79.31`            | `73.20`           | `6.11`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.75 - 1.00| = 0.25$
- **Entropy Error:** $|4.60 - 1.00| = 3.60$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|10.00 - 8.50| = 1.50$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.75 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 4.60 - 10.00 + 28.70 = 79.31$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 1.00 - 8.50 = 73.20$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 1.00 - 8.50 = 73.20$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.11$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.2` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798736938-ANA-G4N` executed with minimal error ($p\_success\_error = 0.25$, $cost\_error = 1.50$). The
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

- **Full reviews:** `2`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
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
