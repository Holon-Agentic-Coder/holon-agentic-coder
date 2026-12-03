# Plan Calibration Report: P-1796318107-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796318083-hac-pytest-migrate-unittest-b6/P-1796318107-ANA-G4N.md`](P-1796318107-ANA-G4N.md)
- **Execution ID:** `E-1796318605-ANA-G4N`
- **Execution Branch:** `I-1796318083-hac-pytest-migrate-unittest-b6/P-1796318107-ANA-G4N/E-1796318605-ANA-G4N/_`
- **Intent Branch:** `I-1796318083-hac-pytest-migrate-unittest-b6/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T19:47:33.000Z`
- **Evaluated Commit SHA:** `529dacf4edb93e31d8a95fc09eb87bd679b0b6e8`
- **Base SHA:** `4f22567f0536c55afbbd75b306e35838bcd86aa2`
- **Merge-Base SHA:** `4f22567f0536c55afbbd75b306e35838bcd86aa2`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.76`             | `1.55`            | `4.21`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `25.00`            | `21.25`           | `3.75`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `44.67`            | `59.29`           | `14.62`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `44.67`            | `59.29`           | `14.62`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|5.76 - 1.55| = 4.21$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|25.00 - 21.25| = 3.75$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 80.0 + 0.5 \times 2.0 - 0.3 \times 5.76 - 25.00 = 44.67$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 2.0 - 0.3 \times 1.55 - 21.25 = 59.29$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 2.0 - 0.3 \times 1.55 - 21.25 = 59.29$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +14.62$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.0` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796318107-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 3.75$). The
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
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 17 docstring(s) and removed 2
comment(s) across 17 changed file(s).

- Changed files checked: 17
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 17
- Removed comments (not '# why:'): 2
