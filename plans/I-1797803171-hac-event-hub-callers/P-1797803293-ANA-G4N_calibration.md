# Plan Calibration Report: P-1797803293-ANA-G4N

- **Plan Reference:** [`plans/I-1797803171-hac-event-hub-callers/P-1797803293-ANA-G4N.md`](P-1797803293-ANA-G4N.md)
- **Execution ID:** `E-1797803575-ANA-G4N`
- **Execution Branch:** `I-1797803171-hac-event-hub-callers/P-1797803293-ANA-G4N/E-1797803575-ANA-G4N/_`
- **Intent Branch:** `I-1797803171-hac-event-hub-callers/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T22:34:39.000Z`
- **Evaluated Commit SHA:** `c09f2f269af1ab409b9006f565ccd9dac8afc86d`
- **Base SHA:** `a80b1f39dcc3df130ceff423460a6f252a87e97e`
- **Merge-Base SHA:** `a80b1f39dcc3df130ceff423460a6f252a87e97e`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `165,479`
- **Execution Duration:** `1018.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.34`             | `1.18`            | `3.16`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.00`            | `11.05`           | `1.95`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `69.33`            | `75.35`           | `6.02`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `69.33`            | `75.35`           | `6.02`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|4.34 - 1.18| = 3.16$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|13.00 - 11.05| = 1.95$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 4.34 - 13.00 + 9.63 = 69.33$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 1.18 - 11.05 = 75.35$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 1.18 - 11.05 = 75.35$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +6.02$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.8` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797803293-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.95$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
