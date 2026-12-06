# Plan Calibration Report: P-1796595479-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796595452-hac-fail-closed-null-touch-set/P-1796595479-ANA-G4N.md`](P-1796595479-ANA-G4N.md)
- **Execution ID:** `E-1796595745-ANA-G4N`
- **Execution Branch:** `I-1796595452-hac-fail-closed-null-touch-set/P-1796595479-ANA-G4N/E-1796595745-ANA-G4N/_`
- **Intent Branch:** `I-1796595452-hac-fail-closed-null-touch-set/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-06T23:03:11.000Z`
- **Evaluated Commit SHA:** `3a102c76f20c36a8c8cca3d8335fbb423c282218`
- **Base SHA:** `ab96b0334f9ff75deff22bd15ef893e789874685`
- **Merge-Base SHA:** `ab96b0334f9ff75deff22bd15ef893e789874685`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `2.40`             | `0.64`            | `1.76`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `47.03`            | `41.71`           | `5.32`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `47.03`            | `41.71`           | `5.32`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|2.40 - 0.64| = 1.76$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 45.0 + 0.5 \times 4.0 - 0.3 \times 2.40 - 6.00 + 12.15 = 47.03$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 4.0 - 0.3 \times 0.64 - 5.10 = 41.71$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 4.0 - 0.3 \times 0.64 - 5.10 = 41.71$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.32$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.0` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796595479-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 0.90$). The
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
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
