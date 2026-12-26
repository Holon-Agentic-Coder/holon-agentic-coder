# Plan Calibration Report: P-1798290544-ANA-G4N

- **Plan Reference:** [`plans/I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N.md`](P-1798290544-ANA-G4N.md)
- **Execution ID:** `E-1798291935-ANA-G4N`
- **Execution Branch:** `I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N/E-1798291935-ANA-G4N/_`
- **Intent Branch:** `I-1798290487-hac-streamed-fixes-kept/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T15:47:31.000Z`
- **Evaluated Commit SHA:** `d35d5f76b9f79ba021b0749b0c638fb892855dbf`
- **Base SHA:** `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf`
- **Merge-Base SHA:** `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `1ce1e2dc7954ea7bdebd81e896f0e1fa284a9abf` with the target
  branch)
- **Actual Tokens:** `281,911`
- **Execution Duration:** `926.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `10.30`            | `2.71`            | `7.59`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `17.00`            | `14.45`           | `2.55`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `6.00`             | `6.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `79.91`            | `77.74`           | `2.17`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `79.91`            | `77.74`           | `2.17`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|10.30 - 2.71| = 7.59$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|17.00 - 14.45| = 2.55$
- **Learning Value Error:** $|6.00 - 6.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 90.0 + 0.5 \times 6.0 - 0.3 \times 10.30 - 17.00 + 23.20 = 79.91$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 6.0 - 0.3 \times 2.71 - 14.45 = 77.74$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 6.0 - 0.3 \times 2.71 - 14.45 = 77.74$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.17$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `8.9` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798290544-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 2.55$). The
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
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `4` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
