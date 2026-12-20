# Plan Calibration Report: P-1797773663-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797773525-hac-watch-slots-card-filter/P-1797773663-ANA-G4N.md`](P-1797773663-ANA-G4N.md)
- **Execution ID:** `E-1797773885-ANA-G4N`
- **Execution Branch:** `I-1797773525-hac-watch-slots-card-filter/P-1797773663-ANA-G4N/E-1797773885-ANA-G4N/_`
- **Intent Branch:** `I-1797773525-hac-watch-slots-card-filter/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T14:03:58.000Z`
- **Evaluated Commit SHA:** `3165028dd463359de4adb3fb848e74ef1a63476e`
- **Base SHA:** `07eed9ca967c1cd71b22a5e7129464da0f79bb40`
- **Merge-Base SHA:** `07eed9ca967c1cd71b22a5e7129464da0f79bb40`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `122,637`
- **Execution Duration:** `891.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.80`             | `1.00`            | `0.20`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.90`             | `0.70`            | `2.20`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `70.00`            | `70.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `20.00`            | `17.00`           | `3.00`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `46.08`            | `53.79`           | `7.71`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `46.08`            | `53.79`           | `7.71`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.80 - 1.00| = 0.20$
- **Entropy Error:** $|2.90 - 0.70| = 2.20$
- **Impact Error:** $|70.00 - 70.00| = 0.00$
- **Cost Error:** $|20.00 - 17.00| = 3.00$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.80 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 2.90 - 20.00 + 9.95 = 46.08$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 0.70 - 17.00 = 53.79$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 70.0 + 0.5 \times 2.0 - 0.3 \times 0.70 - 17.00 = 53.79$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.71$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.2` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797773663-ANA-G4N` executed with minimal error ($p\_success\_error = 0.20$, $cost\_error = 3.00$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
