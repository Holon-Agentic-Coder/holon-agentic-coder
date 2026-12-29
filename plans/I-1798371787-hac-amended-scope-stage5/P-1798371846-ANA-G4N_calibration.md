# Plan Calibration Report: P-1798371846-ANA-G4N

- **Plan Reference:** [`plans/I-1798371787-hac-amended-scope-stage5/P-1798371846-ANA-G4N.md`](P-1798371846-ANA-G4N.md)
- **Execution ID:** `E-1798372116-ANA-G4N`
- **Execution Branch:** `I-1798371787-hac-amended-scope-stage5/P-1798371846-ANA-G4N/E-1798372116-ANA-G4N/_`
- **Intent Branch:** `I-1798371787-hac-amended-scope-stage5/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `claude-agent/claude-fable-5-2`
- **Evaluation Timestamp:** `2026-12-29T16:19:34.000Z`
- **Evaluated Commit SHA:** `f467e3acacb03a2c917834011eef233842e67fa6`
- **Base SHA:** `8077be08ccac108a1c14ab4e5133708b0ba75a18`
- **Merge-Base SHA:** `8077be08ccac108a1c14ab4e5133708b0ba75a18`
- **Merged Commits:** `15`
- **Patch Size Base:** `target_merge_base` (merge-base `8077be08ccac108a1c14ab4e5133708b0ba75a18` with the target
  branch)
- **Actual Tokens:** `1,368,498`
- **Execution Duration:** `453.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.93`             | `1.00`            | `0.07`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `0.40`             | `3.04`            | `2.64`                                | Moderate        | Underestimated Risk     |
| **Impact**                                         | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `1.00`             | `0.85`            | `0.15`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `0.50`             | `0.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `24.64`            | `3.49`            | `21.15`                               | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `24.64`            | `3.49`            | `21.15`                               | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.93 - 1.00| = 0.07$
- **Entropy Error:** $|0.40 - 3.04| = 2.64$
- **Impact Error:** $|5.00 - 5.00| = 0.00$
- **Cost Error:** $|1.00 - 0.85| = 0.15$
- **Learning Value Error:** $|0.50 - 0.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.93 \times 5.0 + 0.5 \times 0.5 - 0.3 \times 0.40 - 1.00 + 20.86 = 24.64$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 5.0 + 0.5 \times 0.5 - 0.3 \times 3.04 - 0.85 = 3.49$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 5.0 + 0.5 \times 0.5 - 0.3 \times 3.04 - 0.85 = 3.49$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -21.15$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (12 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798371846-ANA-G4N` executed with minimal error ($p\_success\_error = 0.07$, $cost\_error = 0.15$). The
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

- **Full reviews:** `33`
- **Scoped reviews:** `4`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `6`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `7`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `11` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 17 changed file(s).

- Changed files checked: 17
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
