# Plan Calibration Report: P-1798861130-ANA-G4N-3

- **Plan Reference:**
  [`plans/I-1798270949-hac-amend-interrupted-resume/P-1798271319-CLA-CF5.2/P-1798861130-ANA-G4N-3.md`](P-1798861130-ANA-G4N-3.md)
- **Execution ID:** `E-1798873219-ANA-G4N`
- **Execution Branch:**
  `I-1798270949-hac-amend-interrupted-resume/P-1798271319-CLA-CF5.2/P-1798861130-ANA-G4N-3/E-1798873219-ANA-G4N/_`
- **Intent Branch:** `I-1798270949-hac-amend-interrupted-resume/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-02T08:56:09.000Z`
- **Evaluated Commit SHA:** `a7680639d26b3470cfa2d7cf5e4ae9ad45aa1ba0`
- **Base SHA:** `f6f1e0a5f47c5faa18cf2018f4df1643575cf07d`
- **Merge-Base SHA:** `f6f1e0a5f47c5faa18cf2018f4df1643575cf07d`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `353,514`
- **Execution Duration:** `1721.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.50`             | `0.74`            | `3.76`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.50`            | `12.32`           | `2.18`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `82.88`            | `74.46`           | `8.42`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `82.88`            | `74.46`           | `8.42`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|4.50 - 0.74| = 3.76$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|14.50 - 12.32| = 2.18$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 4.50 - 14.50 + 24.48 = 82.88$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 0.74 - 12.32 = 74.46$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 0.74 - 12.32 = 74.46$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -8.42$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.3` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798861130-ANA-G4N-3` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.18$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 36 changed file(s).

- Changed files checked: 36
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
