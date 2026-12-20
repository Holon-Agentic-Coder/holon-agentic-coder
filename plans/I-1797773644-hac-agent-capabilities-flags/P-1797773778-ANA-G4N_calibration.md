# Plan Calibration Report: P-1797773778-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797773644-hac-agent-capabilities-flags/P-1797773778-ANA-G4N.md`](P-1797773778-ANA-G4N.md)
- **Execution ID:** `E-1797774050-ANA-G4N`
- **Execution Branch:** `I-1797773644-hac-agent-capabilities-flags/P-1797773778-ANA-G4N/E-1797774050-ANA-G4N/_`
- **Intent Branch:** `I-1797773644-hac-agent-capabilities-flags/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T14:07:08.000Z`
- **Evaluated Commit SHA:** `dab531d13d37900a246a9b1795448546e4049c04`
- **Base SHA:** `9ebd63f3b6b0347f71ade7dc8219b505f83b3cea`
- **Merge-Base SHA:** `9ebd63f3b6b0347f71ade7dc8219b505f83b3cea`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `144,334`
- **Execution Duration:** `983.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.00`             | `1.32`            | `2.68`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `44.25`            | `44.45`           | `0.20`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `44.25`            | `44.45`           | `0.20`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|4.00 - 1.32| = 2.68$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 50.0 + 0.5 \times 5.0 - 0.3 \times 4.00 - 9.00 + 9.95 = 44.25$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 5.0 - 0.3 \times 1.32 - 7.65 = 44.45$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 5.0 - 0.3 \times 1.32 - 7.65 = 44.45$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.20$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.3` (13 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797773778-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 1.35$). The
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
comment(s) across 18 changed file(s).

- Changed files checked: 18
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
