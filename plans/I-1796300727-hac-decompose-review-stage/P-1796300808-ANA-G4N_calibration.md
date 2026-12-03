# Plan Calibration Report: P-1796300808-ANA-G4N

- **Plan Reference:** [`plans/I-1796300727-hac-decompose-review-stage/P-1796300808-ANA-G4N.md`](P-1796300808-ANA-G4N.md)
- **Execution ID:** `E-1796301109-ANA-G4N`
- **Execution Branch:** `I-1796300727-hac-decompose-review-stage/P-1796300808-ANA-G4N/E-1796301109-ANA-G4N/_`
- **Intent Branch:** `I-1796300727-hac-decompose-review-stage/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T12:57:56.000Z`
- **Evaluated Commit SHA:** `d3d22d26535935811d45e8ad757ee21124a7dcba`
- **Base SHA:** `8df002f5c2e3a17275667ab2349e22409b09327e`
- **Merge-Base SHA:** `8df002f5c2e3a17275667ab2349e22409b09327e`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.51`             | `0.91`            | `3.60`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `65.00`            | `65.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `40.80`            | `53.23`           | `12.43`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `40.80`            | `53.23`           | `12.43`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|4.51 - 0.91| = 3.60$
- **Impact Error:** $|65.00 - 65.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 65.0 + 0.5 \times 2.5 - 0.3 \times 4.51 - 15.00 = 40.80$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 65.0 + 0.5 \times 2.5 - 0.3 \times 0.91 - 12.75 = 53.23$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 65.0 + 0.5 \times 2.5 - 0.3 \times 0.91 - 12.75 = 53.23$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +12.43$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796300808-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.25$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `66.7%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/flow/stages/test_review_keeps_branch.py`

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

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 2 docstring(s) and removed 12
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 2
- Removed comments (not '# why:'): 12
