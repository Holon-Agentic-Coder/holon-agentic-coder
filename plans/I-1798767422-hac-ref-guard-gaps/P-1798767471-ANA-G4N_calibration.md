# Plan Calibration Report: P-1798767471-ANA-G4N

- **Plan Reference:** [`plans/I-1798767422-hac-ref-guard-gaps/P-1798767471-ANA-G4N.md`](P-1798767471-ANA-G4N.md)
- **Execution ID:** `E-1798767744-ANA-G4N`
- **Execution Branch:** `I-1798767422-hac-ref-guard-gaps/P-1798767471-ANA-G4N/E-1798767744-ANA-G4N/_`
- **Intent Branch:** `I-1798767422-hac-ref-guard-gaps/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T02:51:38.000Z`
- **Evaluated Commit SHA:** `2b43c6b65069bb76ba6b5acc0c2932cd63f79228`
- **Base SHA:** `6be557341cd34c3577d52915c4959d972c7afda1`
- **Merge-Base SHA:** `26e7bff3fa9c944411ac352560bd54515f7f7a00`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `26e7bff3fa9c944411ac352560bd54515f7f7a00` with the target
  branch)
- **Actual Tokens:** `118,881`
- **Execution Duration:** `257.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.76`             | `0.81`            | `3.95`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `16.00`            | `13.60`           | `2.40`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `81.62`            | `72.66`           | `8.96`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `81.62`            | `72.66`           | `8.96`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|4.76 - 0.81| = 3.95$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|16.00 - 13.60| = 2.40$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 85.0 + 0.5 \times 3.0 - 0.3 \times 4.76 - 16.00 + 28.70 = 81.62$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 3.0 - 0.3 \times 0.81 - 13.60 = 72.66$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 3.0 - 0.3 \times 0.81 - 13.60 = 72.66$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -8.96$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.6` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798767471-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 2.40$). The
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

- **Full reviews:** `2`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
