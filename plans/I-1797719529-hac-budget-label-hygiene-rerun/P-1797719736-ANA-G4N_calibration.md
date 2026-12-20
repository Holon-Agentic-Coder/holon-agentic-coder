# Plan Calibration Report: P-1797719736-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797719529-hac-budget-label-hygiene-rerun/P-1797719736-ANA-G4N.md`](P-1797719736-ANA-G4N.md)
- **Execution ID:** `E-1797773755-ANA-G4N`
- **Execution Branch:** `I-1797719529-hac-budget-label-hygiene-rerun/P-1797719736-ANA-G4N/E-1797773755-ANA-G4N/_`
- **Intent Branch:** `I-1797719529-hac-budget-label-hygiene-rerun/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T14:31:12.000Z`
- **Evaluated Commit SHA:** `6394980d10b435c57e19036f406de105ab1fe76b`
- **Base SHA:** `762f7761f7e3591835e7e3e85d1facd3cafc49ee`
- **Merge-Base SHA:** `762f7761f7e3591835e7e3e85d1facd3cafc49ee`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `216,752`
- **Execution Duration:** `1341.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.80`             | `1.00`            | `0.20`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.60`             | `1.14`            | `2.46`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `70.00`            | `70.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.50`            | `12.32`           | `2.18`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `52.26`            | `59.84`           | `7.59`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `52.26`            | `59.84`           | `7.59`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.80 - 1.00| = 0.20$
- **Entropy Error:** $|3.60 - 1.14| = 2.46$
- **Impact Error:** $|70.00 - 70.00| = 0.00$
- **Cost Error:** $|14.50 - 12.32| = 2.18$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.80 \times 70.0 + 0.5 \times 5.0 - 0.3 \times 3.60 - 14.50 + 9.34 = 52.26$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 70.0 + 0.5 \times 5.0 - 0.3 \times 1.14 - 12.32 = 59.84$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 70.0 + 0.5 \times 5.0 - 0.3 \times 1.14 - 12.32 = 59.84$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.59$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.7` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797719736-ANA-G4N` executed with minimal error ($p\_success\_error = 0.20$, $cost\_error = 2.18$). The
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
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
