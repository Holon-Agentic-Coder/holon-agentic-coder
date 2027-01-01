# Plan Calibration Report: P-1798738995-ANA-G4N

- **Plan Reference:** [`plans/I-1798738934-hac-late-launch-refusals/P-1798738995-ANA-G4N.md`](P-1798738995-ANA-G4N.md)
- **Execution ID:** `E-1798767079-ANA-G4N`
- **Execution Branch:** `I-1798738934-hac-late-launch-refusals/P-1798738995-ANA-G4N/E-1798767079-ANA-G4N/_`
- **Intent Branch:** `I-1798738934-hac-late-launch-refusals/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T03:28:14.000Z`
- **Evaluated Commit SHA:** `7833059890f3f994368f120307dacef5ee60c511`
- **Base SHA:** `6be557341cd34c3577d52915c4959d972c7afda1`
- **Merge-Base SHA:** `6be557341cd34c3577d52915c4959d972c7afda1`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `6be557341cd34c3577d52915c4959d972c7afda1` with the target
  branch)
- **Actual Tokens:** `312,488`
- **Execution Duration:** `908.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.74`             | `1.00`            | `0.26`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `10.50`            | `2.98`            | `7.52`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `66.00`            | `66.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.50`             | `8.07`            | `1.43`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `67.64`            | `59.79`           | `7.85`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `67.64`            | `59.79`           | `7.85`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.74 - 1.00| = 0.26$
- **Entropy Error:** $|10.50 - 2.98| = 7.52$
- **Impact Error:** $|66.00 - 66.00| = 0.00$
- **Cost Error:** $|9.50 - 8.07| = 1.43$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.74 \times 66.0 + 0.5 \times 5.5 - 0.3 \times 10.50 - 9.50 + 28.70 = 67.64$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 66.0 + 0.5 \times 5.5 - 0.3 \times 2.98 - 8.07 = 59.79$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 66.0 + 0.5 \times 5.5 - 0.3 \times 2.98 - 8.07 = 59.79$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -7.85$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `9.8` (18 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798738995-ANA-G4N` executed with minimal error ($p\_success\_error = 0.26$, $cost\_error = 1.43$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `94.7%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `scripts/unit_test_timings.json`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 23 changed file(s).

- Changed files checked: 23
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
