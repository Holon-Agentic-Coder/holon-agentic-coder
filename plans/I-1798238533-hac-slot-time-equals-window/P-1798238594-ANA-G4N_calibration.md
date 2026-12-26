# Plan Calibration Report: P-1798238594-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798238533-hac-slot-time-equals-window/P-1798238594-ANA-G4N.md`](P-1798238594-ANA-G4N.md)
- **Execution ID:** `E-1798238956-ANA-G4N`
- **Execution Branch:** `I-1798238533-hac-slot-time-equals-window/P-1798238594-ANA-G4N/E-1798238956-ANA-G4N/_`
- **Intent Branch:** `I-1798238533-hac-slot-time-equals-window/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T04:08:29.000Z`
- **Evaluated Commit SHA:** `b34e250a22a0da4678fffda96dc83da2522e186a`
- **Base SHA:** `9fb1feac6c0e46ed2df86c2c7e04dd33d4680ccd`
- **Merge-Base SHA:** `9fb1feac6c0e46ed2df86c2c7e04dd33d4680ccd`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `572,790`
- **Execution Duration:** `2925.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.68`             | `1.00`            | `0.32`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.70`            | `3.04`            | `8.66`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `64.00`            | `64.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `16.50`            | `14.03`           | `2.47`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `7.50`             | `7.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `55.12`            | `52.81`           | `2.30`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `55.12`            | `52.81`           | `2.30`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.68 - 1.00| = 0.32$
- **Entropy Error:** $|11.70 - 3.04| = 8.66$
- **Impact Error:** $|64.00 - 64.00| = 0.00$
- **Cost Error:** $|16.50 - 14.03| = 2.47$
- **Learning Value Error:** $|7.50 - 7.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.68 \times 64.0 + 0.5 \times 7.5 - 0.3 \times 11.70 - 16.50 + 27.86 = 55.12$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 64.0 + 0.5 \times 7.5 - 0.3 \times 3.04 - 14.03 = 52.81$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 64.0 + 0.5 \times 7.5 - 0.3 \times 3.04 - 14.03 = 52.81$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.30$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (22 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798238594-ANA-G4N` executed with minimal error ($p\_success\_error = 0.32$, $cost\_error = 2.47$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `91.7%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/cli/commands/watch_slots_idle.py`
- `apps/sandbox-executor/tests/orchestration/test_watch_slots_table_mode.py`

---

## 6. Review Churn

- **Full reviews:** `3`
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `5` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 27 changed file(s).

- Changed files checked: 27
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
