# Plan Calibration Report: P-1797784120-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797783899-hac-decomposed-parent-scope/P-1797784120-ANA-G4N.md`](P-1797784120-ANA-G4N.md)
- **Execution ID:** `E-1797784357-ANA-G4N`
- **Execution Branch:** `I-1797783899-hac-decomposed-parent-scope/P-1797784120-ANA-G4N/E-1797784357-ANA-G4N/_`
- **Intent Branch:** `I-1797783899-hac-decomposed-parent-scope/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T17:10:03.000Z`
- **Evaluated Commit SHA:** `44e3ed58bd349b6999775a4157b4860972294de7`
- **Base SHA:** `62044368bd53eddb977d39b7597ed778483433a1`
- **Merge-Base SHA:** `62044368bd53eddb977d39b7597ed778483433a1`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `204,061`
- **Execution Duration:** `1546.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.20`             | `1.04`            | `3.16`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `84.00`            | `84.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `68.74`            | `73.79`           | `5.05`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `68.74`            | `73.79`           | `5.05`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|4.20 - 1.04| = 3.16$
- **Impact Error:** $|84.00 - 84.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 84.0 + 0.5 \times 4.0 - 0.3 \times 4.20 - 14.00 + 10.60 = 68.74$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 84.0 + 0.5 \times 4.0 - 0.3 \times 1.04 - 11.90 = 73.79$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 84.0 + 0.5 \times 4.0 - 0.3 \times 1.04 - 11.90 = 73.79$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.05$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.3` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797784120-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.10$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
