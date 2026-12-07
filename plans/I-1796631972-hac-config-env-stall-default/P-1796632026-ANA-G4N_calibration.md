# Plan Calibration Report: P-1796632026-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796631972-hac-config-env-stall-default/P-1796632026-ANA-G4N.md`](P-1796632026-ANA-G4N.md)
- **Execution ID:** `E-1796632304-ANA-G4N`
- **Execution Branch:** `I-1796631972-hac-config-env-stall-default/P-1796632026-ANA-G4N/E-1796632304-ANA-G4N/_`
- **Intent Branch:** `I-1796631972-hac-config-env-stall-default/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T09:27:23.000Z`
- **Evaluated Commit SHA:** `3d4cc0dbb6bdf50396845cc649e3e1436e3b7442`
- **Base SHA:** `d417af94f9e9f924d6349735e687691972b32cdc`
- **Merge-Base SHA:** `d417af94f9e9f924d6349735e687691972b32cdc`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `d417af94f9e9f924d6349735e687691972b32cdc` with the target
  branch)
- **Actual Tokens:** `137,500`
- **Execution Duration:** `1129.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.10`             | `0.30`            | `1.80`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `69.73`            | `65.51`           | `4.22`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `69.73`            | `65.51`           | `4.22`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|2.10 - 0.30| = 1.80$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 2.10 - 9.00 + 11.87 = 69.73$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 0.30 - 7.65 = 65.51$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 0.30 - 7.65 = 65.51$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.22$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796632026-ANA-G4N` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 1.35$). The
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
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
