# Plan Calibration Report: P-1796602955-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796602928-hac-s4-resolver-push-batch-v2/P-1796602955-ANA-G4N.md`](P-1796602955-ANA-G4N.md)
- **Execution ID:** `E-1796603363-ANA-G4N`
- **Execution Branch:** `I-1796602928-hac-s4-resolver-push-batch-v2/P-1796602955-ANA-G4N/E-1796603363-ANA-G4N/_`
- **Intent Branch:** `I-1796602928-hac-s4-resolver-push-batch-v2/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T02:13:50.000Z`
- **Evaluated Commit SHA:** `2efeaeb9d441a093c811ccf995fe5490d47e2adb`
- **Base SHA:** `83ccf7d5860fae519dc7424edcfc2c8b4c01ccbf`
- **Merge-Base SHA:** `83ccf7d5860fae519dc7424edcfc2c8b4c01ccbf`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `83ccf7d5860fae519dc7424edcfc2c8b4c01ccbf` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.10`             | `1.48`            | `6.62`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.50`            | `10.62`           | `1.88`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `72.16`            | `75.94`           | `3.78`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `72.16`            | `75.94`           | `3.78`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|8.10 - 1.48| = 6.62$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|12.50 - 10.62| = 1.88$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 8.10 - 12.50 + 12.84 = 72.16$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 1.48 - 10.62 = 75.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 1.48 - 10.62 = 75.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +3.78$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.8` (11 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796602955-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.88$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `2`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 16 changed file(s).

- Changed files checked: 16
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
