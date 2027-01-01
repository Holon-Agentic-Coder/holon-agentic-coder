# Plan Calibration Report: P-1798736424-ANA-G4N

- **Plan Reference:** [`plans/I-1798736351-hac-review-host-acceptance/P-1798736424-ANA-G4N.md`](P-1798736424-ANA-G4N.md)
- **Execution ID:** `E-1798736706-ANA-G4N`
- **Execution Branch:** `I-1798736351-hac-review-host-acceptance/P-1798736424-ANA-G4N/E-1798736706-ANA-G4N/_`
- **Intent Branch:** `I-1798736351-hac-review-host-acceptance/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T03:33:45.000Z`
- **Evaluated Commit SHA:** `3188d3325835011da23ad5d07606dbba9a2eaaa9`
- **Base SHA:** `6be557341cd34c3577d52915c4959d972c7afda1`
- **Merge-Base SHA:** `6be557341cd34c3577d52915c4959d972c7afda1`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `6be557341cd34c3577d52915c4959d972c7afda1` with the target
  branch)
- **Actual Tokens:** `556,505`
- **Execution Duration:** `2055.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.40`            | `3.04`            | `8.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `18.00`            | `15.30`           | `2.70`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `73.23`            | `67.79`           | `5.44`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `73.23`            | `67.79`           | `5.44`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|11.40 - 3.04| = 8.36$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|18.00 - 15.30| = 2.70$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 82.0 + 0.5 \times 4.0 - 0.3 \times 11.40 - 18.00 + 28.70 = 73.23$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 15.30 = 67.79$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 15.30 = 67.79$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.44$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (16 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798736424-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 2.70$). The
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

- **Full reviews:** `4`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `3`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `6` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 21 changed file(s).

- Changed files checked: 21
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
