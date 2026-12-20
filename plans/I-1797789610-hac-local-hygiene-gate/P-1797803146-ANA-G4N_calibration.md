# Plan Calibration Report: P-1797803146-ANA-G4N

- **Plan Reference:** [`plans/I-1797789610-hac-local-hygiene-gate/P-1797803146-ANA-G4N.md`](P-1797803146-ANA-G4N.md)
- **Execution ID:** `E-1797803337-ANA-G4N`
- **Execution Branch:** `I-1797789610-hac-local-hygiene-gate/P-1797803146-ANA-G4N/E-1797803337-ANA-G4N/_`
- **Intent Branch:** `I-1797789610-hac-local-hygiene-gate/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T22:28:37.000Z`
- **Evaluated Commit SHA:** `1d11cd53be0cad8637cad639b62e5d7df40619b4`
- **Base SHA:** `b1acba01703ed6dea56e6bd6fe1ebd5a8a1ca137`
- **Merge-Base SHA:** `b1acba01703ed6dea56e6bd6fe1ebd5a8a1ca137`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `121,452`
- **Execution Duration:** `947.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.43`             | `0.91`            | `1.52`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `54.47`            | `61.08`           | `6.61`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `54.47`            | `61.08`           | `6.61`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|2.43 - 0.91| = 1.52$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 2.43 - 14.00 + 9.63 = 54.47$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 0.91 - 11.90 = 61.08$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 0.91 - 11.90 = 61.08$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +6.61$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797803146-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 2.10$). The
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
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
