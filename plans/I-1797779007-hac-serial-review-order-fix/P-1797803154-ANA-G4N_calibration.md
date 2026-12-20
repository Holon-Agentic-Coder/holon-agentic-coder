# Plan Calibration Report: P-1797803154-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797779007-hac-serial-review-order-fix/P-1797803154-ANA-G4N.md`](P-1797803154-ANA-G4N.md)
- **Execution ID:** `E-1797803360-ANA-G4N`
- **Execution Branch:** `I-1797779007-hac-serial-review-order-fix/P-1797803154-ANA-G4N/E-1797803360-ANA-G4N/_`
- **Intent Branch:** `I-1797779007-hac-serial-review-order-fix/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T22:46:44.000Z`
- **Evaluated Commit SHA:** `b6d92263e63c3a27eaf6949c2be3d0a53ff2f31b`
- **Base SHA:** `48db5c400d1ce2efdfaa8c386bb4e30383e71218`
- **Merge-Base SHA:** `48db5c400d1ce2efdfaa8c386bb4e30383e71218`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `310,636`
- **Execution Duration:** `1881.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.80`             | `1.03`            | `6.77`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `16.00`            | `13.60`           | `2.40`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `7.00`             | `7.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `41.59`            | `49.59`           | `8.00`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `41.59`            | `49.59`           | `8.00`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|7.80 - 1.03| = 6.77$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|16.00 - 13.60| = 2.40$
- **Learning Value Error:** $|7.00 - 7.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 60.0 + 0.5 \times 7.0 - 0.3 \times 7.80 - 16.00 + 9.63 = 41.59$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 7.0 - 0.3 \times 1.03 - 13.60 = 49.59$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 7.0 - 0.3 \times 1.03 - 13.60 = 49.59$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.00$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.3` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797803154-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 2.40$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
