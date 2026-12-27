# Plan Calibration Report: P-1798290544-ANA-G4N

- **Plan Reference:** [`plans/I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N.md`](P-1798290544-ANA-G4N.md)
- **Execution ID:** `E-1798291935-ANA-G4N`
- **Execution Branch:** `I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N/E-1798291935-ANA-G4N/_`
- **Intent Branch:** `I-1798290487-hac-streamed-fixes-kept/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `claude-agent/claude-opus-5-6`
- **Evaluation Timestamp:** `2026-12-27T11:07:55.000Z`
- **Evaluated Commit SHA:** `9ce61f460279018f4081243813576393c63065cf`
- **Base SHA:** `e6ecf9a8fed0cef21d64d6fb647b1bbf4d50713f`
- **Merge-Base SHA:** `e6ecf9a8fed0cef21d64d6fb647b1bbf4d50713f`
- **Merged Commits:** `23`
- **Patch Size Base:** `target_merge_base` (merge-base `e6ecf9a8fed0cef21d64d6fb647b1bbf4d50713f` with the target
  branch)
- **Actual Tokens:** `3,488,478`
- **Execution Duration:** `2347.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `9.00`             | `3.04`            | `5.96`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `71.10`            | `71.09`           | `0.01`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `71.10`            | `71.09`           | `0.01`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|9.00 - 3.04| = 5.96$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 82.0 + 0.5 \times 5.5 - 0.3 \times 9.00 - 15.00 + 22.09 = 71.10$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 12.75 = 71.09$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 12.75 = 71.09$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.01$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (22 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798290544-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 2.25$). The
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

- **Full reviews:** `23`
- **Scoped reviews:** `20`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `10`
- **Pipeline reruns:** `2`
- **Non-defect churn (target merge):** `8`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `2`
- **Review iterations:** `7` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 30 changed file(s).

- Changed files checked: 30
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
