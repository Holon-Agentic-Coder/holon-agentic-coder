# Plan Calibration Report: P-1796304003-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796303979-hac-shallow-wrapper-lint-ratchet/P-1796304003-ANA-G4N.md`](P-1796304003-ANA-G4N.md)
- **Execution ID:** `E-1796304305-ANA-G4N`
- **Execution Branch:** `I-1796303979-hac-shallow-wrapper-lint-ratchet/P-1796304003-ANA-G4N/E-1796304305-ANA-G4N/_`
- **Intent Branch:** `I-1796303979-hac-shallow-wrapper-lint-ratchet/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T14:01:23.000Z`
- **Evaluated Commit SHA:** `0d83d49e6cac0eb6f2957bda3676a5efbca7b42b`
- **Base SHA:** `c862eb11fa27addfe47b2a0a3cceffd8a7e3d92c`
- **Merge-Base SHA:** `c862eb11fa27addfe47b2a0a3cceffd8a7e3d92c`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.22`             | `0.98`            | `4.24`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `65.00`            | `65.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `16.00`            | `13.60`           | `2.40`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `39.18`            | `52.61`           | `13.43`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `39.18`            | `52.61`           | `13.43`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|5.22 - 0.98| = 4.24$
- **Impact Error:** $|65.00 - 65.00| = 0.00$
- **Cost Error:** $|16.00 - 13.60| = 2.40$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 65.0 + 0.5 \times 3.0 - 0.3 \times 5.22 - 16.00 = 39.18$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 65.0 + 0.5 \times 3.0 - 0.3 \times 0.98 - 13.60 = 52.61$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 65.0 + 0.5 \times 3.0 - 0.3 \times 0.98 - 13.60 = 52.61$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +13.43$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.1` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796304003-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.40$). The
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
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
