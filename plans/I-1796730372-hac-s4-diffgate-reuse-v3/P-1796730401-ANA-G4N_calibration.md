# Plan Calibration Report: P-1796730401-ANA-G4N

- **Plan Reference:** [`plans/I-1796730372-hac-s4-diffgate-reuse-v3/P-1796730401-ANA-G4N.md`](P-1796730401-ANA-G4N.md)
- **Execution ID:** `E-1796730629-ANA-G4N`
- **Execution Branch:** `I-1796730372-hac-s4-diffgate-reuse-v3/P-1796730401-ANA-G4N/E-1796730629-ANA-G4N/_`
- **Intent Branch:** `I-1796730372-hac-s4-diffgate-reuse-v3/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-08T12:37:37.000Z`
- **Evaluated Commit SHA:** `a9ab5315342af088368cf5e751a5f4bfea303be5`
- **Base SHA:** `4aa9dc52794cf00ad7944be35b6b902c69bd2454`
- **Merge-Base SHA:** `4aa9dc52794cf00ad7944be35b6b902c69bd2454`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `4aa9dc52794cf00ad7944be35b6b902c69bd2454` with the target
  branch)
- **Actual Tokens:** `256,350`
- **Execution Duration:** `927.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.20`             | `1.50`            | `4.70`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `72.32`            | `75.15`           | `2.83`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `72.32`            | `75.15`           | `2.83`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|6.20 - 1.50| = 4.70$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 85.0 + 0.5 \times 5.0 - 0.3 \times 6.20 - 14.00 + 12.58 = 72.32$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 5.0 - 0.3 \times 1.50 - 11.90 = 75.15$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 5.0 - 0.3 \times 1.50 - 11.90 = 75.15$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.83$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.9` (8 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796730401-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.10$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `87.5%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/lazy_exports.json`

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 13 changed file(s).

- Changed files checked: 13
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
