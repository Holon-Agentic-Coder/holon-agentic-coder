# Plan Calibration Report: P-1798238578-ANA-G4N

- **Plan Reference:** [`plans/I-1798238518-hac-limit-rule-calibrate/P-1798238578-ANA-G4N.md`](P-1798238578-ANA-G4N.md)
- **Execution ID:** `E-1798238978-ANA-G4N`
- **Execution Branch:** `I-1798238518-hac-limit-rule-calibrate/P-1798238578-ANA-G4N/E-1798238978-ANA-G4N/_`
- **Intent Branch:** `I-1798238518-hac-limit-rule-calibrate/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T22:16:46.000Z`
- **Evaluated Commit SHA:** `a7441367a57e87cc306d6ba072885241191067a7`
- **Base SHA:** `2f7e59fdce7cfbafc59dcba9a759315fae3f4299`
- **Merge-Base SHA:** `2f7e59fdce7cfbafc59dcba9a759315fae3f4299`
- **Merged Commits:** `11`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `205,969`
- **Execution Duration:** `988.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.75`             | `1.00`            | `0.25`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.95`            | `3.04`            | `8.91`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `142.00`           | `142.00`          | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `35.30`            | `30.00`           | `5.30`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `7.60`             | `7.60`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `93.50`            | `114.89`          | `21.39`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `93.50`            | `114.89`          | `21.39`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.75 - 1.00| = 0.25$
- **Entropy Error:** $|11.95 - 3.04| = 8.91$
- **Impact Error:** $|142.00 - 142.00| = 0.00$
- **Cost Error:** $|35.30 - 30.00| = 5.30$
- **Learning Value Error:** $|7.60 - 7.60| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.75 \times 142.0 + 0.5 \times 7.6 - 0.3 \times 11.95 - 35.30 + 22.09 = 93.50$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 142.0 + 0.5 \times 7.6 - 0.3 \times 3.04 - 30.00 = 114.89$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 142.0 + 0.5 \times 7.6 - 0.3 \times 3.04 - 30.00 = 114.89$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +21.39$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (32 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798238578-ANA-G4N` executed with minimal error ($p\_success\_error = 0.25$, $cost\_error = 5.30$). The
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

- **Full reviews:** `17`
- **Scoped reviews:** `6`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `5`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `6`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 38 changed file(s).

- Changed files checked: 38
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
