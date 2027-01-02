# Plan Calibration Report: P-1798796285-ANA-G4N

- **Plan Reference:** [`plans/I-1798796233-agy-7-c2363/P-1798796285-ANA-G4N.md`](P-1798796285-ANA-G4N.md)
- **Execution ID:** `E-1798796575-ANA-G4N`
- **Execution Branch:** `I-1798796233-agy-7-c2363/P-1798796285-ANA-G4N/E-1798796575-ANA-G4N/_`
- **Intent Branch:** `I-1798796233-agy-7-c2363/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T10:21:35.000Z`
- **Evaluated Commit SHA:** `bc7fcfe38aefd2e42b602ea25a12d6f6720adcbc`
- **Base SHA:** `6324f19512400d4d38a4e17d256b3db65f35537a`
- **Merge-Base SHA:** `6324f19512400d4d38a4e17d256b3db65f35537a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `265,145`
- **Execution Duration:** `1331.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.70`             | `1.00`            | `0.30`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.20`             | `0.87`            | `4.33`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `50.81`            | `56.34`           | `5.53`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `50.81`            | `56.34`           | `5.53`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.70 - 1.00| = 0.30$
- **Entropy Error:** $|5.20 - 0.87| = 4.33$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.70 \times 75.0 + 0.5 \times 4.0 - 0.3 \times 5.20 - 24.00 + 21.87 = 50.81$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 4.0 - 0.3 \times 0.87 - 20.40 = 56.34$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 4.0 - 0.3 \times 0.87 - 20.40 = 56.34$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.53$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.8` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798796285-ANA-G4N` executed with minimal error ($p\_success\_error = 0.30$, $cost\_error = 3.60$). The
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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
