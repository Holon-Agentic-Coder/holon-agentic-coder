# Plan Calibration Report: P-1798274382-ANA-G4N

- **Plan Reference:** [`plans/I-1798274333-hac-container-acceptance/P-1798274382-ANA-G4N.md`](P-1798274382-ANA-G4N.md)
- **Execution ID:** `E-1798274601-ANA-G4N`
- **Execution Branch:** `I-1798274333-hac-container-acceptance/P-1798274382-ANA-G4N/E-1798274601-ANA-G4N/_`
- **Intent Branch:** `I-1798274333-hac-container-acceptance/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T12:26:41.000Z`
- **Evaluated Commit SHA:** `a9e4f7864fe5014948fc8cd0c2197f655aad0863`
- **Base SHA:** `31eef0d6160c35639fed2310cb6ac523953e36d0`
- **Merge-Base SHA:** `31eef0d6160c35639fed2310cb6ac523953e36d0`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `31eef0d6160c35639fed2310cb6ac523953e36d0` with the target
  branch)
- **Actual Tokens:** `206,218`
- **Execution Duration:** `773.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.80`             | `1.00`            | `0.20`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.80`             | `1.18`            | `4.62`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `19.00`            | `16.15`           | `2.85`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `76.73`            | `70.25`           | `6.48`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `76.73`            | `70.25`           | `6.48`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.80 - 1.00| = 0.20$
- **Entropy Error:** $|5.80 - 1.18| = 4.62$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|19.00 - 16.15| = 2.85$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.80 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 5.80 - 19.00 + 27.72 = 76.73$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 1.18 - 16.15 = 70.25$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 3.5 - 0.3 \times 1.18 - 16.15 = 70.25$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.48$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.8` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798274382-ANA-G4N` executed with minimal error ($p\_success\_error = 0.20$, $cost\_error = 2.85$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
