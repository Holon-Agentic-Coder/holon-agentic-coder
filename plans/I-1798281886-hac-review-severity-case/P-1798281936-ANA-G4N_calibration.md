# Plan Calibration Report: P-1798281936-ANA-G4N

- **Plan Reference:** [`plans/I-1798281886-hac-review-severity-case/P-1798281936-ANA-G4N.md`](P-1798281936-ANA-G4N.md)
- **Execution ID:** `E-1798282102-ANA-G4N`
- **Execution Branch:** `I-1798281886-hac-review-severity-case/P-1798281936-ANA-G4N/E-1798282102-ANA-G4N/_`
- **Intent Branch:** `I-1798281886-hac-review-severity-case/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T11:31:24.000Z`
- **Evaluated Commit SHA:** `66238af9c0d1635ce13fd39a18e25be1666bd750`
- **Base SHA:** `31eef0d6160c35639fed2310cb6ac523953e36d0`
- **Merge-Base SHA:** `31eef0d6160c35639fed2310cb6ac523953e36d0`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `31eef0d6160c35639fed2310cb6ac523953e36d0` with the target
  branch)
- **Actual Tokens:** `59,261`
- **Execution Duration:** `351.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.18`             | `0.43`            | `1.75`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `67.82`            | `47.97`           | `19.85`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `67.82`            | `47.97`           | `19.85`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|2.18 - 0.43| = 1.75$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 55.0 + 0.5 \times 1.5 - 0.3 \times 2.18 - 9.00 + 26.67 = 67.82$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 1.5 - 0.3 \times 0.43 - 7.65 = 47.97$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 1.5 - 0.3 \times 0.43 - 7.65 = 47.97$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -19.85$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.3` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798281936-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 1.35$). The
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
- **Pipeline runs:** `2`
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
