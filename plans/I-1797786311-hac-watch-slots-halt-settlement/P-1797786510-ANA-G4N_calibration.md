# Plan Calibration Report: P-1797786510-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797786311-hac-watch-slots-halt-settlement/P-1797786510-ANA-G4N.md`](P-1797786510-ANA-G4N.md)
- **Execution ID:** `E-1797786787-ANA-G4N`
- **Execution Branch:** `I-1797786311-hac-watch-slots-halt-settlement/P-1797786510-ANA-G4N/E-1797786787-ANA-G4N/_`
- **Intent Branch:** `I-1797786311-hac-watch-slots-halt-settlement/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T17:49:56.000Z`
- **Evaluated Commit SHA:** `8a6779bb3b02d1666e05ca3216a6c03ac261c5d1`
- **Base SHA:** `d8e9078342a28a7696b2814d14f8dbb9a74236ed`
- **Merge-Base SHA:** `d8e9078342a28a7696b2814d14f8dbb9a74236ed`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `574,613`
- **Execution Duration:** `1535.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.20`             | `0.85`            | `4.35`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `58.00`            | `58.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.50`             | `7.22`            | `1.28`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `52.09`            | `52.78`           | `0.69`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `52.09`            | `52.78`           | `0.69`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|5.20 - 0.85| = 4.35$
- **Impact Error:** $|58.00 - 58.00| = 0.00$
- **Cost Error:** $|8.50 - 7.22| = 1.28$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 58.0 + 0.5 \times 4.5 - 0.3 \times 5.20 - 8.50 + 10.60 = 52.09$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 58.0 + 0.5 \times 4.5 - 0.3 \times 0.85 - 7.22 = 52.78$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 58.0 + 0.5 \times 4.5 - 0.3 \times 0.85 - 7.22 = 52.78$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.69$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.7` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797786510-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.28$). The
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
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
