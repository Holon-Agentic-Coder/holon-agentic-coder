# Plan Calibration Report: P-1796298053-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1796298028-hac-decompose-entrypoint-review/P-1796298053-ANA-G4N-2.md`](P-1796298053-ANA-G4N-2.md)
- **Execution ID:** `E-1796298275-ANA-G4N`
- **Execution Branch:** `I-1796298028-hac-decompose-entrypoint-review/P-1796298053-ANA-G4N-2/E-1796298275-ANA-G4N/_`
- **Intent Branch:** `I-1796298028-hac-decompose-entrypoint-review/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T12:28:30.000Z`
- **Evaluated Commit SHA:** `eba1279c23ff5cb6eb64ce1c453099e8c6cace84`
- **Base SHA:** `b1729db7ad3493d6e7eb67d87c66c3552ff6871a`
- **Merge-Base SHA:** `b1729db7ad3493d6e7eb67d87c66c3552ff6871a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.00`             | `0.88`            | `2.12`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.20`             | `3.20`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `53.62`            | `65.69`           | `12.07`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `53.62`            | `65.69`           | `12.07`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|3.00 - 0.88| = 2.12$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|3.20 - 3.20| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 72.0 + 0.5 \times 3.2 - 0.3 \times 3.00 - 9.00 = 53.62$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 3.2 - 0.3 \times 0.88 - 7.65 = 65.69$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 3.2 - 0.3 \times 0.88 - 7.65 = 65.69$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +12.07$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.8` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796298053-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.35$). The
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
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
