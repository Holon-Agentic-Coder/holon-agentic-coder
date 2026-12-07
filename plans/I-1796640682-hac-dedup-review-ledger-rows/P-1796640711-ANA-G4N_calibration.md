# Plan Calibration Report: P-1796640711-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796640682-hac-dedup-review-ledger-rows/P-1796640711-ANA-G4N.md`](P-1796640711-ANA-G4N.md)
- **Execution ID:** `E-1796640986-ANA-G4N`
- **Execution Branch:** `I-1796640682-hac-dedup-review-ledger-rows/P-1796640711-ANA-G4N/E-1796640986-ANA-G4N/_`
- **Intent Branch:** `I-1796640682-hac-dedup-review-ledger-rows/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T11:28:56.000Z`
- **Evaluated Commit SHA:** `eb8c378241f7423cc5112fffacd50d211d83d022`
- **Base SHA:** `1e6aa04ba8950ea5e5fae263ce578a9beb01e888`
- **Merge-Base SHA:** `1e6aa04ba8950ea5e5fae263ce578a9beb01e888`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `1e6aa04ba8950ea5e5fae263ce578a9beb01e888` with the target
  branch)
- **Actual Tokens:** `362,175`
- **Execution Duration:** `1325.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.52`             | `0.75`            | `0.77`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `11.00`            | `9.35`            | `1.65`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `67.58`            | `66.68`           | `0.90`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `67.58`            | `66.68`           | `0.90`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|1.52 - 0.75| = 0.77$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|11.00 - 9.35| = 1.65$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 75.0 + 0.5 \times 2.5 - 0.3 \times 1.52 - 11.00 + 11.78 = 67.58$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 2.5 - 0.3 \times 0.75 - 9.35 = 66.68$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 2.5 - 0.3 \times 0.75 - 9.35 = 66.68$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.90$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.4` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796640711-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 1.65$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
