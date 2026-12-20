# Plan Calibration Report: P-1797773869-ANA-G4N

- **Plan Reference:** [`plans/I-1797773733-hac-event-hub-daemon/P-1797773869-ANA-G4N.md`](P-1797773869-ANA-G4N.md)
- **Execution ID:** `E-1797774078-ANA-G4N`
- **Execution Branch:** `I-1797773733-hac-event-hub-daemon/P-1797773869-ANA-G4N/E-1797774078-ANA-G4N/_`
- **Intent Branch:** `I-1797773733-hac-event-hub-daemon/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T15:04:30.000Z`
- **Evaluated Commit SHA:** `4e38bf4c6ad96545bb50cca5dc8a1422d358fae9`
- **Base SHA:** `8d18f27770755aa16acf60efb6cd03a726ecca2e`
- **Merge-Base SHA:** `fcda68c0bb5336f1522e5c289a0f68098c0212ba`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `fcda68c0bb5336f1522e5c289a0f68098c0212ba` with the target
  branch)
- **Actual Tokens:** `411,608`
- **Execution Duration:** `1567.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `9.50`             | `3.04`            | `6.46`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.30`            | `11.30`           | `2.00`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `68.80`            | `75.54`           | `6.74`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `68.80`            | `75.54`           | `6.74`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|9.50 - 3.04| = 6.46$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|13.30 - 11.30| = 2.00$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 85.0 + 0.5 \times 5.5 - 0.3 \times 9.50 - 13.30 + 9.95 = 68.80$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 11.30 = 75.54$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 11.30 = 75.54$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +6.74$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (11 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797773869-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.00$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 16 changed file(s).

- Changed files checked: 16
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
