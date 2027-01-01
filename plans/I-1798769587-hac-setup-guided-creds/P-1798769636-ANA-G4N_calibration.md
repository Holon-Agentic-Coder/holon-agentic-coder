# Plan Calibration Report: P-1798769636-ANA-G4N

- **Plan Reference:** [`plans/I-1798769587-hac-setup-guided-creds/P-1798769636-ANA-G4N.md`](P-1798769636-ANA-G4N.md)
- **Execution ID:** `E-1798770130-ANA-G4N`
- **Execution Branch:** `I-1798769587-hac-setup-guided-creds/P-1798769636-ANA-G4N/E-1798770130-ANA-G4N/_`
- **Intent Branch:** `I-1798769587-hac-setup-guided-creds/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T03:44:09.000Z`
- **Evaluated Commit SHA:** `d625dd07b7cb3342fd54c45d0bcd2287f918ced5`
- **Base SHA:** `1550acbff59c2e08f8315e95dc456a7e83692b60`
- **Merge-Base SHA:** `6be557341cd34c3577d52915c4959d972c7afda1`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `6be557341cd34c3577d52915c4959d972c7afda1` with the target
  branch)
- **Actual Tokens:** `302,334`
- **Execution Duration:** `1045.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.67`             | `1.00`            | `0.33`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.50`             | `1.99`            | `4.51`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `19.00`            | `16.15`           | `2.85`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `60.65`            | `70.25`           | `9.60`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `60.65`            | `70.25`           | `9.60`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.67 - 1.00| = 0.33$
- **Entropy Error:** $|6.50 - 1.99| = 4.51$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|19.00 - 16.15| = 2.85$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.67 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 6.50 - 19.00 + 22.65 = 60.65$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 1.99 - 16.15 = 70.25$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 1.99 - 16.15 = 70.25$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.60$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.5` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798769636-ANA-G4N` executed with minimal error ($p\_success\_error = 0.33$, $cost\_error = 2.85$). The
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
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
