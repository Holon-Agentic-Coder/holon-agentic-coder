# Plan Calibration Report: P-1798792293-ANA-G4N

- **Plan Reference:** [`plans/I-1798792240-agy-5-c2084/P-1798792293-ANA-G4N.md`](P-1798792293-ANA-G4N.md)
- **Execution ID:** `E-1798792480-ANA-G4N`
- **Execution Branch:** `I-1798792240-agy-5-c2084/P-1798792293-ANA-G4N/E-1798792480-ANA-G4N/_`
- **Intent Branch:** `I-1798792240-agy-5-c2084/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T09:06:09.000Z`
- **Evaluated Commit SHA:** `088bb7498a0709f706ef2cf173074870176966df`
- **Base SHA:** `ca87ca7aae4e259bd55fd5ead53e13bf1c58207e`
- **Merge-Base SHA:** `ca87ca7aae4e259bd55fd5ead53e13bf1c58207e`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `119,485`
- **Execution Duration:** `801.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.83`             | `1.00`            | `0.17`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.50`             | `0.43`            | `3.07`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `21.00`            | `17.85`           | `3.15`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `68.72`            | `64.52`           | `4.20`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `68.72`            | `64.52`           | `4.20`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.83 - 1.00| = 0.17$
- **Entropy Error:** $|3.50 - 0.43| = 3.07$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|21.00 - 17.85| = 3.15$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.83 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 3.50 - 21.00 + 21.87 = 68.72$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 0.43 - 17.85 = 64.52$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 5.0 - 0.3 \times 0.43 - 17.85 = 64.52$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.20$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.3` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798792293-ANA-G4N` executed with minimal error ($p\_success\_error = 0.17$, $cost\_error = 3.15$). The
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
