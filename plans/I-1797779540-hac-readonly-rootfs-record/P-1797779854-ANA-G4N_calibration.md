# Plan Calibration Report: P-1797779854-ANA-G4N

- **Plan Reference:** [`plans/I-1797779540-hac-readonly-rootfs-record/P-1797779854-ANA-G4N.md`](P-1797779854-ANA-G4N.md)
- **Execution ID:** `E-1797781422-ANA-G4N`
- **Execution Branch:** `I-1797779540-hac-readonly-rootfs-record/P-1797779854-ANA-G4N/E-1797781422-ANA-G4N/_`
- **Intent Branch:** `I-1797779540-hac-readonly-rootfs-record/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T16:13:21.000Z`
- **Evaluated Commit SHA:** `f5ea53e6ce05ea4619786850c04c063d49a21c3a`
- **Base SHA:** `536c760e0f0b3cb591a244fc5d76913d8665cf0a`
- **Merge-Base SHA:** `536c760e0f0b3cb591a244fc5d76913d8665cf0a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `81,008`
- **Execution Duration:** `1145.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.05`             | `0.18`            | `0.87`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `86.33`            | `84.40`           | `1.93`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `86.33`            | `84.40`           | `1.93`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|1.05 - 0.18| = 0.87$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 90.0 + 0.5 \times 2.5 - 0.3 \times 1.05 - 8.00 + 10.60 = 86.33$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 2.5 - 0.3 \times 0.18 - 6.80 = 84.40$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 2.5 - 0.3 \times 0.18 - 6.80 = 84.40$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.93$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.5` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797779854-ANA-G4N` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 1.20$). The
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
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
