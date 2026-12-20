# Plan Calibration Report: P-1797777097-ANA-G4N

- **Plan Reference:** [`plans/I-1797776914-hac-issue-only-resume/P-1797777097-ANA-G4N.md`](P-1797777097-ANA-G4N.md)
- **Execution ID:** `E-1797777375-ANA-G4N`
- **Execution Branch:** `I-1797776914-hac-issue-only-resume/P-1797777097-ANA-G4N/E-1797777375-ANA-G4N/_`
- **Intent Branch:** `I-1797776914-hac-issue-only-resume/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T15:10:58.000Z`
- **Evaluated Commit SHA:** `86463551532bcab98b315dc374f4d65234f17949`
- **Base SHA:** `c25cfc4255e79268c044f752a85f7196d1c1e445`
- **Merge-Base SHA:** `c25cfc4255e79268c044f752a85f7196d1c1e445`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `495,986`
- **Execution Duration:** `1518.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `2.43`             | `0.65`            | `1.78`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `30.00`            | `30.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.50`             | `5.52`            | `0.98`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `30.42`            | `25.54`           | `4.88`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `30.42`            | `25.54`           | `4.88`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|2.43 - 0.65| = 1.78$
- **Impact Error:** $|30.00 - 30.00| = 0.00$
- **Cost Error:** $|6.50 - 5.52| = 0.98$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 30.0 + 0.5 \times 2.5 - 0.3 \times 2.43 - 6.50 + 10.60 = 30.42$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 30.0 + 0.5 \times 2.5 - 0.3 \times 0.65 - 5.52 = 25.54$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 30.0 + 0.5 \times 2.5 - 0.3 \times 0.65 - 5.52 = 25.54$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -4.88$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.0` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797777097-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 0.98$). The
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
