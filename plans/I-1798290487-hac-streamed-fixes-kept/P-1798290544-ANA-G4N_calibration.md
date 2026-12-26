# Plan Calibration Report: P-1798290544-ANA-G4N

- **Plan Reference:** [`plans/I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N.md`](P-1798290544-ANA-G4N.md)
- **Execution ID:** `E-1798291935-ANA-G4N`
- **Execution Branch:** `I-1798290487-hac-streamed-fixes-kept/P-1798290544-ANA-G4N/E-1798291935-ANA-G4N/_`
- **Intent Branch:** `I-1798290487-hac-streamed-fixes-kept/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T17:49:29.000Z`
- **Evaluated Commit SHA:** `0c298e41610450e79b8bf92e560bdb544c44c05f`
- **Base SHA:** `a2b16a2202e058cf45b2c5892dceed216692afa5`
- **Merge-Base SHA:** `a2b16a2202e058cf45b2c5892dceed216692afa5`
- **Merged Commits:** `2`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `287,496`
- **Execution Duration:** `1064.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.40`            | `3.04`            | `8.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `67.99`            | `70.94`           | `2.95`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `67.99`            | `70.94`           | `2.95`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|11.40 - 3.04| = 8.36$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 11.40 - 24.00 + 22.96 = 67.99$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 20.40 = 70.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 20.40 = 70.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.95$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (14 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798290544-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 3.60$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `87.5%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/review/loop_runtime.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/loop_iteration.py`

---

## 6. Review Churn

- **Full reviews:** `3`
- **Scoped reviews:** `4`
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
comment(s) across 20 changed file(s).

- Changed files checked: 20
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
