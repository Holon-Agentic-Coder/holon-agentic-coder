# Plan Calibration Report: P-1796301158-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796301134-hac-split-test-preflight-pytest/P-1796301158-ANA-G4N.md`](P-1796301158-ANA-G4N.md)
- **Execution ID:** `E-1796301446-ANA-G4N`
- **Execution Branch:** `I-1796301134-hac-split-test-preflight-pytest/P-1796301158-ANA-G4N/E-1796301446-ANA-G4N/_`
- **Intent Branch:** `I-1796301134-hac-split-test-preflight-pytest/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T15:14:14.000Z`
- **Evaluated Commit SHA:** `3e42d2b677f793a3326581ada65ae8a993df1e3f`
- **Base SHA:** `ca57b27f076f679a61b9a0fc90c81e9df3377e80`
- **Merge-Base SHA:** `ca57b27f076f679a61b9a0fc90c81e9df3377e80`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `ca57b27f076f679a61b9a0fc90c81e9df3377e80` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.87`             | `1.00`            | `0.13`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.34`             | `1.88`            | `1.46`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.80`             | `1.80`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `33.75`            | `43.44`           | `9.69`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `33.75`            | `43.44`           | `9.69`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.87 - 1.00| = 0.13$
- **Entropy Error:** $|3.34 - 1.88| = 1.46$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|1.80 - 1.80| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.87 \times 55.0 + 0.5 \times 1.8 - 0.3 \times 3.34 - 14.00 = 33.75$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 1.8 - 0.3 \times 1.88 - 11.90 = 43.44$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 1.8 - 0.3 \times 1.88 - 11.90 = 43.44$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.69$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.1` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796301158-ANA-G4N` executed with minimal error ($p\_success\_error = 0.13$, $cost\_error = 2.10$). The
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
- **Approval carry-overs:** `3`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `3`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
