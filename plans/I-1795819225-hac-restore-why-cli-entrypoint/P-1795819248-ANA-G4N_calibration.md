# Plan Calibration Report: P-1795819248-ANA-G4N

- **Plan Reference:**
  [`plans/I-1795819225-hac-restore-why-cli-entrypoint/P-1795819248-ANA-G4N.md`](P-1795819248-ANA-G4N.md)
- **Execution ID:** `E-1795819539-ANA-G4N`
- **Execution Branch:** `I-1795819225-hac-restore-why-cli-entrypoint/P-1795819248-ANA-G4N/E-1795819539-ANA-G4N/_`
- **Intent Branch:** `I-1795819225-hac-restore-why-cli-entrypoint/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-01T01:15:05.000Z`
- **Evaluated Commit SHA:** `a9a113ddfa1fdff78ad8438532baf11b8234ceec`
- **Base SHA:** `ec6fa9773545f36b20d0509bde8bb7ff8964d210`
- **Merge-Base SHA:** `ec6fa9773545f36b20d0509bde8bb7ff8964d210`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `ec6fa9773545f36b20d0509bde8bb7ff8964d210` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.00`             | `0.53`            | `1.47`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `54.00`            | `54.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate            |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `44.04`            | `50.24`           | `6.20`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `44.04`            | `50.24`           | `6.20`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|2.00 - 0.53| = 1.47$
- **Impact Error:** $|54.00 - 54.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 54.0 + 0.5 \times 3.0 - 0.3 \times 2.00 - 6.00 = 44.04$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 54.0 + 0.5 \times 3.0 - 0.3 \times 0.53 - 5.10 = 50.24$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 54.0 + 0.5 \times 3.0 - 0.3 \times 0.53 - 5.10 = 50.24$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +6.20$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (8 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1795819248-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 0.90$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `5`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 13 changed file(s).

- Changed files checked: 13
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
