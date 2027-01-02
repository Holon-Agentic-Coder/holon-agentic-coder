# Plan Calibration Report: P-1798792380-ANA-G4N

- **Plan Reference:** [`plans/I-1798792327-agy-7-c2258/P-1798792380-ANA-G4N.md`](P-1798792380-ANA-G4N.md)
- **Execution ID:** `E-1798792685-ANA-G4N`
- **Execution Branch:** `I-1798792327-agy-7-c2258/P-1798792380-ANA-G4N/E-1798792685-ANA-G4N/_`
- **Intent Branch:** `I-1798792327-agy-7-c2258/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T09:26:15.000Z`
- **Evaluated Commit SHA:** `f9e5420e2bfbf11d2efd8ffecb4307c5b4b4945f`
- **Base SHA:** `2ddf1da5c2bc8061b665285f0781c4694d362e10`
- **Merge-Base SHA:** `2ddf1da5c2bc8061b665285f0781c4694d362e10`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `381,487`
- **Execution Duration:** `1572.3s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.69`             | `1.00`            | `0.31`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.50`             | `1.86`            | `5.64`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.50`            | `11.47`           | `2.03`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `67.02`            | `75.22`           | `8.20`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `67.02`            | `75.22`           | `8.20`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.69 - 1.00| = 0.31$
- **Entropy Error:** $|7.50 - 1.86| = 5.64$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|13.50 - 11.47| = 2.03$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.69 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 7.50 - 13.50 + 21.87 = 67.02$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 1.86 - 11.47 = 75.22$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.5 - 0.3 \times 1.86 - 11.47 = 75.22$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.20$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.1` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798792380-ANA-G4N` executed with minimal error ($p\_success\_error = 0.31$, $cost\_error = 2.03$). The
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
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
