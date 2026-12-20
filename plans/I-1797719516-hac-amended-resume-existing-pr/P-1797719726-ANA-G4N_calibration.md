# Plan Calibration Report: P-1797719726-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797719516-hac-amended-resume-existing-pr/P-1797719726-ANA-G4N.md`](P-1797719726-ANA-G4N.md)
- **Execution ID:** `E-1797774390-ANA-G4N`
- **Execution Branch:** `I-1797719516-hac-amended-resume-existing-pr/P-1797719726-ANA-G4N/E-1797774390-ANA-G4N/_`
- **Intent Branch:** `I-1797719516-hac-amended-resume-existing-pr/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T14:11:56.000Z`
- **Evaluated Commit SHA:** `6483f6b3e58b46d3f02e9e97bfdd36c70c7b8698`
- **Base SHA:** `c0101342c4351a383ae2dd21fcc36c7a385a00b8`
- **Merge-Base SHA:** `c0101342c4351a383ae2dd21fcc36c7a385a00b8`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `179,485`
- **Execution Duration:** `986.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `2.08`             | `0.64`            | `1.44`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `24.00`            | `24.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `5.50`             | `4.67`            | `0.83`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `26.31`            | `20.64`           | `5.67`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `26.31`            | `20.64`           | `5.67`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|2.08 - 0.64| = 1.44$
- **Impact Error:** $|24.00 - 24.00| = 0.00$
- **Cost Error:** $|5.50 - 4.67| = 0.83$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 2.08 - 5.50 + 9.34 = 26.31$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 0.64 - 4.67 = 20.64$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 24.0 + 0.5 \times 3.0 - 0.3 \times 0.64 - 4.67 = 20.64$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.67$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.0` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797719726-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 0.83$). The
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
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
