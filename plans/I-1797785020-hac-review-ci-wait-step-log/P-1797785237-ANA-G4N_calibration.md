# Plan Calibration Report: P-1797785237-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797785020-hac-review-ci-wait-step-log/P-1797785237-ANA-G4N.md`](P-1797785237-ANA-G4N.md)
- **Execution ID:** `E-1797785490-ANA-G4N`
- **Execution Branch:** `I-1797785020-hac-review-ci-wait-step-log/P-1797785237-ANA-G4N/E-1797785490-ANA-G4N/_`
- **Intent Branch:** `I-1797785020-hac-review-ci-wait-step-log/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T17:22:38.000Z`
- **Evaluated Commit SHA:** `6cbbd71e3f81ac69042ba3a8531d0dbf468cbeb2`
- **Base SHA:** `b29181212a85455c849585262a113fb67b379577`
- **Merge-Base SHA:** `b29181212a85455c849585262a113fb67b379577`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `199,284`
- **Execution Duration:** `1239.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.10`             | `0.42`            | `1.68`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `42.67`            | `37.97`           | `4.70`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `42.67`            | `37.97`           | `4.70`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|2.10 - 0.42| = 1.68$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 2.10 - 9.00 + 10.60 = 42.67$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 0.42 - 7.65 = 37.97$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 0.42 - 7.65 = 37.97$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.70$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.2` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797785237-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 1.35$). The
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
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
