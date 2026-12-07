# Plan Calibration Report: P-1796630739-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796630712-hac-resolver-in-scope-nit-rules/P-1796630739-ANA-G4N.md`](P-1796630739-ANA-G4N.md)
- **Execution ID:** `E-1796630945-ANA-G4N`
- **Execution Branch:** `I-1796630712-hac-resolver-in-scope-nit-rules/P-1796630739-ANA-G4N/E-1796630945-ANA-G4N/_`
- **Intent Branch:** `I-1796630712-hac-resolver-in-scope-nit-rules/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T08:42:51.000Z`
- **Evaluated Commit SHA:** `3eb8648478935c916e70a93a07f9bd3f31cc10ce`
- **Base SHA:** `de54ca82c94a9352dce9f023a1ce77e88a2a6e47`
- **Merge-Base SHA:** `de54ca82c94a9352dce9f023a1ce77e88a2a6e47`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `de54ca82c94a9352dce9f023a1ce77e88a2a6e47` with the target
  branch)
- **Actual Tokens:** `230,553`
- **Execution Duration:** `1042.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.60`             | `0.46`            | `3.14`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `73.39`            | `71.21`           | `2.18`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `73.39`            | `71.21`           | `2.18`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|3.60 - 0.46| = 3.14$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 78.0 + 0.5 \times 2.0 - 0.3 \times 3.60 - 9.00 + 11.49 = 73.39$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 2.0 - 0.3 \times 0.46 - 7.65 = 71.21$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 2.0 - 0.3 \times 0.46 - 7.65 = 71.21$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.18$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.4` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796630739-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 1.35$). The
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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
