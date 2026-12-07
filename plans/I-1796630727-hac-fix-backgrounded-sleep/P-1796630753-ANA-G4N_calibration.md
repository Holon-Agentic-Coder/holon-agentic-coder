# Plan Calibration Report: P-1796630753-ANA-G4N

- **Plan Reference:** [`plans/I-1796630727-hac-fix-backgrounded-sleep/P-1796630753-ANA-G4N.md`](P-1796630753-ANA-G4N.md)
- **Execution ID:** `E-1796631033-ANA-G4N`
- **Execution Branch:** `I-1796630727-hac-fix-backgrounded-sleep/P-1796630753-ANA-G4N/E-1796631033-ANA-G4N/_`
- **Intent Branch:** `I-1796630727-hac-fix-backgrounded-sleep/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T10:30:10.000Z`
- **Evaluated Commit SHA:** `827d8190653ca05754ef18ac383aa16af3f6f72f`
- **Base SHA:** `98aa040906a7ccbf03ca8916bf5399be3935ddab`
- **Merge-Base SHA:** `98aa040906a7ccbf03ca8916bf5399be3935ddab`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `98aa040906a7ccbf03ca8916bf5399be3935ddab` with the target
  branch)
- **Actual Tokens:** `103,660`
- **Execution Duration:** `935.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.16`             | `0.19`            | `1.97`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `65.00`            | `65.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.50`             | `6.38`            | `1.12`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.64`            | `60.56`           | `1.92`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `58.64`            | `60.56`           | `1.92`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|2.16 - 0.19| = 1.97$
- **Impact Error:** $|65.00 - 65.00| = 0.00$
- **Cost Error:** $|7.50 - 6.38| = 1.12$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 65.0 + 0.5 \times 4.0 - 0.3 \times 2.16 - 7.50 + 11.49 = 58.64$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 65.0 + 0.5 \times 4.0 - 0.3 \times 0.19 - 6.38 = 60.56$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 65.0 + 0.5 \times 4.0 - 0.3 \times 0.19 - 6.38 = 60.56$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +1.92$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.5` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796630753-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 1.12$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `3`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `3`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
