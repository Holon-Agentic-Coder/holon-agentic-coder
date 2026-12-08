# Plan Calibration Report: P-1796725510-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796725480-hac-cal-tool-call-count-key/P-1796725510-ANA-G4N.md`](P-1796725510-ANA-G4N.md)
- **Execution ID:** `E-1796725731-ANA-G4N`
- **Execution Branch:** `I-1796725480-hac-cal-tool-call-count-key/P-1796725510-ANA-G4N/E-1796725731-ANA-G4N/_`
- **Intent Branch:** `I-1796725480-hac-cal-tool-call-count-key/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-08T11:09:48.000Z`
- **Evaluated Commit SHA:** `8b4f2b344072e8b81842bf47ccc1a023dc47d073`
- **Base SHA:** `dc6692f90df5c94ffee5cd451d02848fbc6637f9`
- **Merge-Base SHA:** `dc6692f90df5c94ffee5cd451d02848fbc6637f9`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `dc6692f90df5c94ffee5cd451d02848fbc6637f9` with the target
  branch)
- **Actual Tokens:** `143,456`
- **Execution Duration:** `790.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.00`             | `0.48`            | `1.52`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.00`            | `8.50`            | `1.50`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `72.81`            | `72.86`           | `0.05`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `72.81`            | `72.86`           | `0.05`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|2.00 - 0.48| = 1.52$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|10.00 - 8.50| = 1.50$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 80.0 + 0.5 \times 3.0 - 0.3 \times 2.00 - 10.00 + 11.51 = 72.81$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 3.0 - 0.3 \times 0.48 - 8.50 = 72.86$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 3.0 - 0.3 \times 0.48 - 8.50 = 72.86$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.05$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.5` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796725510-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 1.50$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
