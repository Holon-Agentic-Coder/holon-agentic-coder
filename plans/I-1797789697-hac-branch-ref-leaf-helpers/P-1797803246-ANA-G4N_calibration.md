# Plan Calibration Report: P-1797803246-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797789697-hac-branch-ref-leaf-helpers/P-1797803246-ANA-G4N.md`](P-1797803246-ANA-G4N.md)
- **Execution ID:** `E-1797803534-ANA-G4N`
- **Execution Branch:** `I-1797789697-hac-branch-ref-leaf-helpers/P-1797803246-ANA-G4N/E-1797803534-ANA-G4N/_`
- **Intent Branch:** `I-1797789697-hac-branch-ref-leaf-helpers/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T22:25:39.000Z`
- **Evaluated Commit SHA:** `c2bb820acb1cf68e7e566865eb1c23c5842e1dc3`
- **Base SHA:** `67044d5f08b3560a04bb294331a16a6f1e7566dc`
- **Merge-Base SHA:** `67044d5f08b3560a04bb294331a16a6f1e7566dc`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `395,343`
- **Execution Duration:** `1436.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.20`             | `1.47`            | `4.73`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.00`            | `11.05`           | `1.95`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `57.77`            | `65.01`           | `7.24`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `57.77`            | `65.01`           | `7.24`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|6.20 - 1.47| = 4.73$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|13.00 - 11.05| = 1.95$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 75.0 + 0.5 \times 3.0 - 0.3 \times 6.20 - 13.00 + 9.63 = 57.77$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 3.0 - 0.3 \times 1.47 - 11.05 = 65.01$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 3.0 - 0.3 \times 1.47 - 11.05 = 65.01$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.24$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.8` (16 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797803246-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 1.95$). The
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
comment(s) across 21 changed file(s).

- Changed files checked: 21
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
