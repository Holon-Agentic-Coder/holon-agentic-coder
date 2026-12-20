# Plan Calibration Report: P-1797776833-ANA-G4N

- **Plan Reference:** [`plans/I-1797776669-hac-break-flow-guard-cycle/P-1797776833-ANA-G4N.md`](P-1797776833-ANA-G4N.md)
- **Execution ID:** `E-1797777048-ANA-G4N`
- **Execution Branch:** `I-1797776669-hac-break-flow-guard-cycle/P-1797776833-ANA-G4N/E-1797777048-ANA-G4N/_`
- **Intent Branch:** `I-1797776669-hac-break-flow-guard-cycle/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T15:09:35.000Z`
- **Evaluated Commit SHA:** `2a28587e1e7f99d3aa63647e6e17d64d9428f795`
- **Base SHA:** `93e991283976c32729ea8c16669f09eda356fbc3`
- **Merge-Base SHA:** `93e991283976c32729ea8c16669f09eda356fbc3`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `105,725`
- **Execution Duration:** `1833.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.58`             | `0.26`            | `1.32`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `26.00`            | `26.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `25.54`            | `19.02`           | `6.52`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `25.54`            | `19.02`           | `6.52`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|1.58 - 0.26| = 1.32$
- **Impact Error:** $|26.00 - 26.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 26.0 + 0.5 \times 1.5 - 0.3 \times 1.58 - 9.00 + 10.60 = 25.54$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 26.0 + 0.5 \times 1.5 - 0.3 \times 0.26 - 7.65 = 19.02$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 26.0 + 0.5 \times 1.5 - 0.3 \times 0.26 - 7.65 = 19.02$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.52$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.7` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797776833-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 1.35$). The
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
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
