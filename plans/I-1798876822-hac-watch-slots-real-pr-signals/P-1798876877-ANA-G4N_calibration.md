# Plan Calibration Report: P-1798876877-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798876822-hac-watch-slots-real-pr-signals/P-1798876877-ANA-G4N.md`](P-1798876877-ANA-G4N.md)
- **Execution ID:** `E-1798877106-ANA-G4N`
- **Execution Branch:** `I-1798876822-hac-watch-slots-real-pr-signals/P-1798876877-ANA-G4N/E-1798877106-ANA-G4N/_`
- **Intent Branch:** `I-1798876822-hac-watch-slots-real-pr-signals/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-02T08:55:54.000Z`
- **Evaluated Commit SHA:** `bc53ac5292154b508e7f7509eddf7e72f509e9b4`
- **Base SHA:** `919997eb25b5475bc998ab8448a52768e9d8f1c1`
- **Merge-Base SHA:** `afcc5e62d6e6f5b1457588c9fd548ac127c5a927`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `afcc5e62d6e6f5b1457588c9fd548ac127c5a927` with the target
  branch)
- **Actual Tokens:** `287,158`
- **Execution Duration:** `1386.0s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.40`            | `2.37`            | `9.03`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.35`            | `53.14`           | `5.21`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `58.35`            | `53.14`           | `5.21`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|11.40 - 2.37| = 9.03$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 72.0 + 0.5 \times 4.5 - 0.3 \times 11.40 - 24.00 + 24.48 = 58.35$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 4.5 - 0.3 \times 2.37 - 20.40 = 53.14$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 4.5 - 0.3 \times 2.37 - 20.40 = 53.14$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.21$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `7.8` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798876877-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 3.60$). The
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
comment(s) across 15 changed file(s).

- Changed files checked: 15
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
