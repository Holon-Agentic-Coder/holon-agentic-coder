# Plan Calibration Report: P-1798767475-ANA-G4N

- **Plan Reference:** [`plans/I-1798767426-hac-guard-tests-own-env/P-1798767475-ANA-G4N.md`](P-1798767475-ANA-G4N.md)
- **Execution ID:** `E-1798767675-ANA-G4N`
- **Execution Branch:** `I-1798767426-hac-guard-tests-own-env/P-1798767475-ANA-G4N/E-1798767675-ANA-G4N/_`
- **Intent Branch:** `I-1798767426-hac-guard-tests-own-env/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T04:18:17.000Z`
- **Evaluated Commit SHA:** `76beed0c51fba1a8df1bd7358bfa6b130fbfe2e6`
- **Base SHA:** `23ca464f5de8581b5565e6b5ea4e778ea087c2fd`
- **Merge-Base SHA:** `1550acbff59c2e08f8315e95dc456a7e83692b60`
- **Merged Commits:** `4`
- **Patch Size Base:** `target_merge_base` (merge-base `1550acbff59c2e08f8315e95dc456a7e83692b60` with the target
  branch)
- **Actual Tokens:** `148,297`
- **Execution Duration:** `303.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.06`             | `0.48`            | `2.58`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `42.00`            | `42.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `51.23`            | `31.71`           | `19.52`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `51.23`            | `31.71`           | `19.52`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|3.06 - 0.48| = 2.58$
- **Impact Error:** $|42.00 - 42.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 42.0 + 0.5 \times 3.5 - 0.3 \times 3.06 - 14.00 + 28.69 = 51.23$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 42.0 + 0.5 \times 3.5 - 0.3 \times 0.48 - 11.90 = 31.71$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 42.0 + 0.5 \times 3.5 - 0.3 \times 0.48 - 11.90 = 31.71$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -19.52$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.5` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798767475-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.10$). The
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
- **Non-defect churn (target merge):** `1`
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
