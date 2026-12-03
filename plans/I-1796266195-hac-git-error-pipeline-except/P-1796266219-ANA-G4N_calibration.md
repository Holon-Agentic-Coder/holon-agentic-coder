# Plan Calibration Report: P-1796266219-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796266195-hac-git-error-pipeline-except/P-1796266219-ANA-G4N.md`](P-1796266219-ANA-G4N.md)
- **Execution ID:** `E-1796266514-ANA-G4N`
- **Execution Branch:** `I-1796266195-hac-git-error-pipeline-except/P-1796266219-ANA-G4N/E-1796266514-ANA-G4N/_`
- **Intent Branch:** `I-1796266195-hac-git-error-pipeline-except/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T04:05:40.000Z`
- **Evaluated Commit SHA:** `d430b918a52b2ffe2c97f00ae5bb6245dc7d6b7f`
- **Base SHA:** `542ff14a8c6a245d68890e0718c39a23317bf3a4`
- **Merge-Base SHA:** `542ff14a8c6a245d68890e0718c39a23317bf3a4`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `542ff14a8c6a245d68890e0718c39a23317bf3a4` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.40`             | `0.80`            | `1.60`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `63.00`            | `63.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.50`             | `8.07`            | `1.43`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `44.96`            | `55.69`           | `10.73`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `44.96`            | `55.69`           | `10.73`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|2.40 - 0.80| = 1.60$
- **Impact Error:** $|63.00 - 63.00| = 0.00$
- **Cost Error:** $|9.50 - 8.07| = 1.43$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 63.0 + 0.5 \times 2.0 - 0.3 \times 2.40 - 9.50 = 44.96$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 63.0 + 0.5 \times 2.0 - 0.3 \times 0.80 - 8.07 = 55.69$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 63.0 + 0.5 \times 2.0 - 0.3 \times 0.80 - 8.07 = 55.69$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +10.73$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.5` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796266219-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.43$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
