# Plan Calibration Report: P-1796326945-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796326919-hac-pytest-migrate-unittest-b14/P-1796326945-ANA-G4N.md`](P-1796326945-ANA-G4N.md)
- **Execution ID:** `E-1796327236-ANA-G4N`
- **Execution Branch:** `I-1796326919-hac-pytest-migrate-unittest-b14/P-1796326945-ANA-G4N/E-1796327236-ANA-G4N/_`
- **Intent Branch:** `I-1796326919-hac-pytest-migrate-unittest-b14/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T20:37:46.000Z`
- **Evaluated Commit SHA:** `afb41781cbe891193cda36fbc04c053263862647`
- **Base SHA:** `0069e4ee9c7805a8d963323d1e3bf1cc666bff72`
- **Merge-Base SHA:** `0069e4ee9c7805a8d963323d1e3bf1cc666bff72`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.00`             | `1.65`            | `6.35`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `76.00`            | `76.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.50`            | `10.62`           | `1.88`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `52.21`            | `66.64`           | `14.43`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `52.21`            | `66.64`           | `14.43`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|8.00 - 1.65| = 6.35$
- **Impact Error:** $|76.00 - 76.00| = 0.00$
- **Cost Error:** $|12.50 - 10.62| = 1.88$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 76.0 + 0.5 \times 3.5 - 0.3 \times 8.00 - 12.50 = 52.21$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 76.0 + 0.5 \times 3.5 - 0.3 \times 1.65 - 10.62 = 66.64$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 76.0 + 0.5 \times 3.5 - 0.3 \times 1.65 - 10.62 = 66.64$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +14.43$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.4` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796326945-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.88$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 1
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 1
