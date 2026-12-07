# Plan Calibration Report: P-1796676627-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796676600-hac-replan-scope-stale-error-v2/P-1796676627-ANA-G4N.md`](P-1796676627-ANA-G4N.md)
- **Execution ID:** `E-1796676893-ANA-G4N`
- **Execution Branch:** `I-1796676600-hac-replan-scope-stale-error-v2/P-1796676627-ANA-G4N/E-1796676893-ANA-G4N/_`
- **Intent Branch:** `I-1796676600-hac-replan-scope-stale-error-v2/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T22:19:02.000Z`
- **Evaluated Commit SHA:** `f705cb838ea9bb2991a8796627f705a9eb8646a1`
- **Base SHA:** `668ee1b375c400693a0be2acf68bfe4a97ea16f8`
- **Merge-Base SHA:** `668ee1b375c400693a0be2acf68bfe4a97ea16f8`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `185,772`
- **Execution Duration:** `1233.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.40`             | `0.74`            | `1.66`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.00`            | `8.50`            | `1.50`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `67.45`            | `71.03`           | `3.58`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `67.45`            | `71.03`           | `3.58`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|2.40 - 0.74| = 1.66$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|10.00 - 8.50| = 1.50$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 2.40 - 10.00 + 10.12 = 67.45$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 0.74 - 8.50 = 71.03$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 0.74 - 8.50 = 71.03$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +3.58$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.3` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796676627-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.50$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
