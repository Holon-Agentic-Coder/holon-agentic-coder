# Plan Calibration Report: P-1798735566-ANA-G4N

- **Plan Reference:** [`plans/I-1798735507-hac-amend-row-names/P-1798735566-ANA-G4N.md`](P-1798735566-ANA-G4N.md)
- **Execution ID:** `E-1798735811-ANA-G4N`
- **Execution Branch:** `I-1798735507-hac-amend-row-names/P-1798735566-ANA-G4N/E-1798735811-ANA-G4N/_`
- **Intent Branch:** `I-1798735507-hac-amend-row-names/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-31T17:35:50.000Z`
- **Evaluated Commit SHA:** `e451e4690855fd8fe9e4ca2672cb1548e06bc2fe`
- **Base SHA:** `e845cba81cb889cc59609b2f84353ce2bd465935`
- **Merge-Base SHA:** `e845cba81cb889cc59609b2f84353ce2bd465935`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `371,869`
- **Execution Duration:** `1714.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.79`             | `1.00`            | `0.21`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.96`             | `1.11`            | `1.85`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `64.26`            | `49.02`           | `15.24`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `64.26`            | `49.02`           | `15.24`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.79 - 1.00| = 0.21$
- **Entropy Error:** $|2.96 - 1.11| = 1.85$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.79 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 2.96 - 9.00 + 28.70 = 64.26$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 1.11 - 7.65 = 49.02$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 1.11 - 7.65 = 49.02$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -15.24$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.6` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798735566-ANA-G4N` executed with minimal error ($p\_success\_error = 0.21$, $cost\_error = 1.35$). The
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
