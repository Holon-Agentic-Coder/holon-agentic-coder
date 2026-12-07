# Plan Calibration Report: P-1796638981-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796638956-hac-inline-shallow-wrappers-s6/P-1796638981-ANA-G4N.md`](P-1796638981-ANA-G4N.md)
- **Execution ID:** `E-1796639219-ANA-G4N`
- **Execution Branch:** `I-1796638956-hac-inline-shallow-wrappers-s6/P-1796638981-ANA-G4N/E-1796639219-ANA-G4N/_`
- **Intent Branch:** `I-1796638956-hac-inline-shallow-wrappers-s6/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T11:00:48.000Z`
- **Evaluated Commit SHA:** `45d25a8df11fb9d788b4340d4df8d2ab29c2db7f`
- **Base SHA:** `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b`
- **Merge-Base SHA:** `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `76dcaa483c714c10e864e6ce6d7a6b4fab31c42b` with the target
  branch)
- **Actual Tokens:** `165,463`
- **Execution Duration:** `1178.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.92`             | `0.51`            | `1.41`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.50`             | `6.38`            | `1.12`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `49.72`            | `44.22`           | `5.50`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `49.72`            | `44.22`           | `5.50`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|1.92 - 0.51| = 1.41$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|7.50 - 6.38| = 1.12$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 1.92 - 7.50 + 11.55 = 49.72$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 0.51 - 6.38 = 44.22$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 0.51 - 6.38 = 44.22$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.50$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796638981-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 1.12$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
