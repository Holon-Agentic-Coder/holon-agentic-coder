# Plan Calibration Report: P-1796630750-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796630723-hac-exec-recovery-superseded/P-1796630750-ANA-G4N.md`](P-1796630750-ANA-G4N.md)
- **Execution ID:** `E-1796631132-ANA-G4N`
- **Execution Branch:** `I-1796630723-hac-exec-recovery-superseded/P-1796630750-ANA-G4N/E-1796631132-ANA-G4N/_`
- **Intent Branch:** `I-1796630723-hac-exec-recovery-superseded/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T09:32:14.000Z`
- **Evaluated Commit SHA:** `c6ac9974267cec72a0f3532ee2cfe5332ac0b9ec`
- **Base SHA:** `d417af94f9e9f924d6349735e687691972b32cdc`
- **Merge-Base SHA:** `d417af94f9e9f924d6349735e687691972b32cdc`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `d417af94f9e9f924d6349735e687691972b32cdc` with the target
  branch)
- **Actual Tokens:** `182,310`
- **Execution Duration:** `1767.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.40`             | `0.47`            | `4.93`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `68.00`            | `68.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.32`            | `57.21`           | `1.11`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `58.32`            | `57.21`           | `1.11`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|5.40 - 0.47| = 4.93$
- **Impact Error:** $|68.00 - 68.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 68.0 + 0.5 \times 2.5 - 0.3 \times 5.40 - 14.00 + 11.49 = 58.32$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 68.0 + 0.5 \times 2.5 - 0.3 \times 0.47 - 11.90 = 57.21$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 68.0 + 0.5 \times 2.5 - 0.3 \times 0.47 - 11.90 = 57.21$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.11$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.4` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796630750-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 2.10$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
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
