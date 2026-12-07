# Plan Calibration Report: P-1796634352-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1796634320-hac-inline-shallow-wrappers-s4/P-1796634352-ANA-G4N-2.md`](P-1796634352-ANA-G4N-2.md)
- **Execution ID:** `E-1796634677-ANA-G4N`
- **Execution Branch:** `I-1796634320-hac-inline-shallow-wrappers-s4/P-1796634352-ANA-G4N-2/E-1796634677-ANA-G4N/_`
- **Intent Branch:** `I-1796634320-hac-inline-shallow-wrappers-s4/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T10:21:44.000Z`
- **Evaluated Commit SHA:** `402a3a618d19f7270f54dc84ff76b860e08f5d69`
- **Base SHA:** `98aa040906a7ccbf03ca8916bf5399be3935ddab`
- **Merge-Base SHA:** `98aa040906a7ccbf03ca8916bf5399be3935ddab`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `98aa040906a7ccbf03ca8916bf5399be3935ddab` with the target
  branch)
- **Actual Tokens:** `105,599`
- **Execution Duration:** `888.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.65`             | `0.38`            | `1.27`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `58.00`            | `58.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.50`             | `6.38`            | `1.12`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.23`            | `52.51`           | `5.72`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `58.23`            | `52.51`           | `5.72`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|1.65 - 0.38| = 1.27$
- **Impact Error:** $|58.00 - 58.00| = 0.00$
- **Cost Error:** $|7.50 - 6.38| = 1.12$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 58.0 + 0.5 \times 2.0 - 0.3 \times 1.65 - 7.50 + 11.87 = 58.23$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 58.0 + 0.5 \times 2.0 - 0.3 \times 0.38 - 6.38 = 52.51$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 58.0 + 0.5 \times 2.0 - 0.3 \times 0.38 - 6.38 = 52.51$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.72$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.1` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796634352-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 1.12$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
