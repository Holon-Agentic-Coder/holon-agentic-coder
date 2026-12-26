# Plan Calibration Report: P-1798238594-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798238533-hac-slot-time-equals-window/P-1798238594-ANA-G4N.md`](P-1798238594-ANA-G4N.md)
- **Execution ID:** `E-1798238956-ANA-G4N`
- **Execution Branch:** `I-1798238533-hac-slot-time-equals-window/P-1798238594-ANA-G4N/E-1798238956-ANA-G4N/_`
- **Intent Branch:** `I-1798238533-hac-slot-time-equals-window/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T07:18:45.000Z`
- **Evaluated Commit SHA:** `c95e741d00e4fbd99bdea5d287d3bb6f1dc83376`
- **Base SHA:** `eec8e7dd880ecdaedea78c93e76107fb8dae6780`
- **Merge-Base SHA:** `72cbcd7731199e4bca6ece86e247900245705670`
- **Merged Commits:** `2`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `374,047`
- **Execution Duration:** `1894.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.60`             | `3.04`            | `5.56`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.00`            | `11.05`           | `1.95`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `83.74`            | `80.29`           | `3.45`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `83.74`            | `80.29`           | `3.45`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|8.60 - 3.04| = 5.56$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|13.00 - 11.05| = 1.95$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 8.60 - 13.00 + 26.87 = 83.74$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 11.05 = 80.29$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 11.05 = 80.29$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -3.45$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (24 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798238594-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 1.95$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `95.8%`
- **Recall (changed files the touch set covered):** `95.8%`

Changed files outside the touch set:

- `apps/sandbox-executor/tests/orchestration/slot_time_rigs.py`

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/orchestration/test_watch_slots_table_mode.py`

---

## 6. Review Churn

- **Full reviews:** `6`
- **Scoped reviews:** `3`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `3`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 29 changed file(s).

- Changed files checked: 29
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
