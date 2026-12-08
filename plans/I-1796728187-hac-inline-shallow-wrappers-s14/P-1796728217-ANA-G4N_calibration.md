# Plan Calibration Report: P-1796728217-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796728187-hac-inline-shallow-wrappers-s14/P-1796728217-ANA-G4N.md`](P-1796728217-ANA-G4N.md)
- **Execution ID:** `E-1796728412-ANA-G4N`
- **Execution Branch:** `I-1796728187-hac-inline-shallow-wrappers-s14/P-1796728217-ANA-G4N/E-1796728412-ANA-G4N/_`
- **Intent Branch:** `I-1796728187-hac-inline-shallow-wrappers-s14/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-08T11:46:52.000Z`
- **Evaluated Commit SHA:** `7cbbfe5b0632029e378b0becdab5156d67bcc508`
- **Base SHA:** `438fa532eef8856f29ba94d595a9a87e7ce65e3c`
- **Merge-Base SHA:** `438fa532eef8856f29ba94d595a9a87e7ce65e3c`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `438fa532eef8856f29ba94d595a9a87e7ce65e3c` with the target
  branch)
- **Actual Tokens:** `93,886`
- **Execution Duration:** `588.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.89`             | `1.00`            | `0.11`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.40`             | `0.32`            | `1.08`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `5.50`             | `4.67`            | `0.83`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `51.09`            | `46.23`           | `4.86`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `51.09`            | `46.23`           | `4.86`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.89 - 1.00| = 0.11$
- **Entropy Error:** $|1.40 - 0.32| = 1.08$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|5.50 - 4.67| = 0.83$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.89 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 1.40 - 5.50 + 11.51 = 51.09$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 0.32 - 4.67 = 46.23$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 0.32 - 4.67 = 46.23$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.86$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796728217-ANA-G4N` executed with minimal error ($p\_success\_error = 0.11$, $cost\_error = 0.83$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
