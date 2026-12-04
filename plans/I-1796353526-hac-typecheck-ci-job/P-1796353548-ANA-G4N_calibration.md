# Plan Calibration Report: P-1796353548-ANA-G4N

- **Plan Reference:** [`plans/I-1796353526-hac-typecheck-ci-job/P-1796353548-ANA-G4N.md`](P-1796353548-ANA-G4N.md)
- **Execution ID:** `E-1796354307-CLA-CO5.5`
- **Execution Branch:** `I-1796353526-hac-typecheck-ci-job/P-1796353548-ANA-G4N/E-1796354307-CLA-CO5.5/_`
- **Intent Branch:** `I-1796353526-hac-typecheck-ci-job/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-5`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-04T04:54:13.000Z`
- **Evaluated Commit SHA:** `c51d5c93b1cd4a33c66ff17e4344041848fdc772`
- **Base SHA:** `548bc698d20d54b2a19712711d958de9e35e638d`
- **Merge-Base SHA:** `548bc698d20d54b2a19712711d958de9e35e638d`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.13`             | `0.72`            | `4.41`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.50`             | `7.22`            | `1.28`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `53.71`            | `69.81`           | `16.10`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `53.71`            | `69.81`           | `16.10`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|5.13 - 0.72| = 4.41$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|8.50 - 7.22| = 1.28$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 5.13 - 8.50 = 53.71$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 0.72 - 7.22 = 69.81$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 0.72 - 7.22 = 69.81$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +16.10$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.3` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796353548-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 1.28$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
