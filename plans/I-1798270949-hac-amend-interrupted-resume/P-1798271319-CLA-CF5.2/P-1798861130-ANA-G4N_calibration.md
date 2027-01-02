# Plan Calibration Report: P-1798861130-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798270949-hac-amend-interrupted-resume/P-1798271319-CLA-CF5.2/P-1798861130-ANA-G4N.md`](P-1798861130-ANA-G4N.md)
- **Execution ID:** `E-1798863070-ANA-G4N`
- **Execution Branch:**
  `I-1798270949-hac-amend-interrupted-resume/P-1798271319-CLA-CF5.2/P-1798861130-ANA-G4N/E-1798863070-ANA-G4N/_`
- **Intent Branch:** `I-1798270949-hac-amend-interrupted-resume/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-02T05:03:37.000Z`
- **Evaluated Commit SHA:** `812e845b5794cda8877afb064f56efee77351ef6`
- **Base SHA:** `10cdeb69b9d96db97c7c3c5d2d5ad8f8f4a523a2`
- **Merge-Base SHA:** `e1369ca7f5f3b08951e4ff848a73c4e82c8e6185`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `340,386`
- **Execution Duration:** `1848.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.80`             | `1.63`            | `6.17`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `16.00`            | `13.60`           | `2.40`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `79.54`            | `72.91`           | `6.63`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `79.54`            | `72.91`           | `6.63`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|7.80 - 1.63| = 6.17$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|16.00 - 13.60| = 2.40$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 7.80 - 16.00 + 24.48 = 79.54$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 1.63 - 13.60 = 72.91$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 4.0 - 0.3 \times 1.63 - 13.60 = 72.91$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.63$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `5.3` (13 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798861130-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 2.40$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `100.0%`
- **Recall (changed files the touch set covered):** `92.3%`

Changed files outside the touch set:

- `apps/sandbox-executor/tests/flow/test_amended_split_resume.py`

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
comment(s) across 20 changed file(s).

- Changed files checked: 20
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
