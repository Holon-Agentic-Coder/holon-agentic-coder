# Plan Calibration Report: P-1798373292-ANA-G4N

- **Plan Reference:** [`plans/I-1798373215-hac-part-owns-criteria/P-1798373292-ANA-G4N.md`](P-1798373292-ANA-G4N.md)
- **Execution ID:** `E-1798529865-CLA-CF5.2`
- **Execution Branch:** `I-1798373215-hac-part-owns-criteria/P-1798373292-ANA-G4N/E-1798529865-CLA-CF5.2/_`
- **Intent Branch:** `I-1798373215-hac-part-owns-criteria/_`
- **Evaluating Agent:** `claude-agent/claude-fable-5-2`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-29T11:18:19.000Z`
- **Evaluated Commit SHA:** `9a99fc2a922535210230c04ea96315f72515bf42`
- **Base SHA:** `7ba0789a50d5005cbceaac5612bb4ac6997ce439`
- **Merge-Base SHA:** `f368568de6c96045189cb7d706c1cd5c53d82629`
- **Merged Commits:** `4`
- **Patch Size Base:** `target_merge_base` (merge-base `f368568de6c96045189cb7d706c1cd5c53d82629` with the target
  branch)
- **Actual Tokens:** `14,051,673`
- **Execution Duration:** `3295.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.60`            | `3.04`            | `8.56`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.00`            | `11.05`           | `1.95`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `45.66`            | `40.04`           | `5.62`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `45.66`            | `40.04`           | `5.62`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|11.60 - 3.04| = 8.56$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|13.00 - 11.05| = 1.95$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 50.0 + 0.5 \times 4.0 - 0.3 \times 11.60 - 13.00 + 21.14 = 45.66$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 11.05 = 40.04$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 11.05 = 40.04$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.62$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (16 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798373292-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 1.95$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `94.1%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/flow/review/test_split_part_acceptance.py`

---

## 6. Review Churn

- **Full reviews:** `3`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `4` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 21 changed file(s).

- Changed files checked: 21
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
