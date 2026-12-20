# Plan Calibration Report: P-1797719727-ANA-G4N

- **Plan Reference:** [`plans/I-1797719517-hac-three-dot-code-diff/P-1797719727-ANA-G4N.md`](P-1797719727-ANA-G4N.md)
- **Execution ID:** `E-1797773736-ANA-G4N`
- **Execution Branch:** `I-1797719517-hac-three-dot-code-diff/P-1797719727-ANA-G4N/E-1797773736-ANA-G4N/_`
- **Intent Branch:** `I-1797719517-hac-three-dot-code-diff/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T13:58:36.000Z`
- **Evaluated Commit SHA:** `76b02bb73262163ad4108ef7203c66da5c5995c8`
- **Base SHA:** `492f6b1258057581b98099540e9cacc6c5b81302`
- **Merge-Base SHA:** `492f6b1258057581b98099540e9cacc6c5b81302`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `117,945`
- **Execution Duration:** `722.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.26`             | `0.30`            | `1.96`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `40.01`            | `38.01`           | `2.00`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `40.01`            | `38.01`           | `2.00`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|2.26 - 0.30| = 1.96$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 2.26 - 9.00 + 9.33 = 40.01$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 0.30 - 7.65 = 38.01$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 0.30 - 7.65 = 38.01$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.00$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797719727-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 1.35$). The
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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
