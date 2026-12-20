# Plan Calibration Report: P-1797805838-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797805786-hac-planner-prompt-no-broad/P-1797805838-ANA-G4N.md`](P-1797805838-ANA-G4N.md)
- **Execution ID:** `E-1797805976-ANA-G4N`
- **Execution Branch:** `I-1797805786-hac-planner-prompt-no-broad/P-1797805838-ANA-G4N/E-1797805976-ANA-G4N/_`
- **Intent Branch:** `I-1797805786-hac-planner-prompt-no-broad/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T22:55:59.000Z`
- **Evaluated Commit SHA:** `126b4a43bfdbc773604e426a82258a857c83f0a4`
- **Base SHA:** `c317c113dcfcd7de1be72e965dc6a5fb2621d5ff`
- **Merge-Base SHA:** `fe12a3d37041e16a8d4c9062d000d3a404f3ac67`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `fe12a3d37041e16a8d4c9062d000d3a404f3ac67` with the target
  branch)
- **Actual Tokens:** `167,578`
- **Execution Duration:** `822.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `3.00`             | `0.52`            | `2.48`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `30.00`            | `30.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `31.53`            | `26.24`           | `5.29`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `31.53`            | `26.24`           | `5.29`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|3.00 - 0.52| = 2.48$
- **Impact Error:** $|30.00 - 30.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 30.0 + 0.5 \times 3.0 - 0.3 \times 3.00 - 6.00 + 9.63 = 31.53$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 30.0 + 0.5 \times 3.0 - 0.3 \times 0.52 - 5.10 = 26.24$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 30.0 + 0.5 \times 3.0 - 0.3 \times 0.52 - 5.10 = 26.24$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.29$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797805838-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 0.90$). The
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
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
