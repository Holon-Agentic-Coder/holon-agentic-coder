# Plan Calibration Report: P-1798792424-ANA-G4N

- **Plan Reference:** [`plans/I-1798792369-agy-8-c2276/P-1798792424-ANA-G4N.md`](P-1798792424-ANA-G4N.md)
- **Execution ID:** `E-1798792676-ANA-G4N`
- **Execution Branch:** `I-1798792369-agy-8-c2276/P-1798792424-ANA-G4N/E-1798792676-ANA-G4N/_`
- **Intent Branch:** `I-1798792369-agy-8-c2276/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T09:30:54.000Z`
- **Evaluated Commit SHA:** `3bf29bd4991a2d0cc935722f71005d123eff29f1`
- **Base SHA:** `c31fd6bd3007512ff117549803f554cd003e4c37`
- **Merge-Base SHA:** `c31fd6bd3007512ff117549803f554cd003e4c37`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `179,659`
- **Execution Duration:** `1128.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.65`             | `1.00`            | `0.35`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.59`             | `1.22`            | `4.37`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `37.00`            | `31.45`           | `5.55`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `38.74`            | `52.43`           | `13.69`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `38.74`            | `52.43`           | `13.69`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.65 - 1.00| = 0.35$
- **Entropy Error:** $|5.59 - 1.22| = 4.37$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|37.00 - 31.45| = 5.55$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.65 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 5.59 - 37.00 + 21.87 = 38.74$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 1.22 - 31.45 = 52.43$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 1.22 - 31.45 = 52.43$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +13.69$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.9` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798792424-ANA-G4N` executed with minimal error ($p\_success\_error = 0.35$, $cost\_error = 5.55$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
