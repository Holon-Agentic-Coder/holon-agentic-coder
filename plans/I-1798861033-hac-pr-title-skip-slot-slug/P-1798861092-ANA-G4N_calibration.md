# Plan Calibration Report: P-1798861092-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798861033-hac-pr-title-skip-slot-slug/P-1798861092-ANA-G4N.md`](P-1798861092-ANA-G4N.md)
- **Execution ID:** `E-1798861264-ANA-G4N`
- **Execution Branch:** `I-1798861033-hac-pr-title-skip-slot-slug/P-1798861092-ANA-G4N/E-1798861264-ANA-G4N/_`
- **Intent Branch:** `I-1798861033-hac-pr-title-skip-slot-slug/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-02T04:21:02.000Z`
- **Evaluated Commit SHA:** `ffeb9159a7c5a4c7eb2dd0567faa140902d44919`
- **Base SHA:** `882fa48bff8959b168a7de26e6962be11b650763`
- **Merge-Base SHA:** `882fa48bff8959b168a7de26e6962be11b650763`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `115,594`
- **Execution Duration:** `518.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.85`             | `0.57`            | `2.28`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.50`             | `8.07`            | `1.43`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `85.58`            | `71.01`           | `14.56`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `85.58`            | `71.01`           | `14.56`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|2.85 - 0.57| = 2.28$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|9.50 - 8.07| = 1.43$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 78.0 + 0.5 \times 2.5 - 0.3 \times 2.85 - 9.50 + 24.48 = 85.58$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 2.5 - 0.3 \times 0.57 - 8.07 = 71.01$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 2.5 - 0.3 \times 0.57 - 8.07 = 71.01$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -14.56$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.8` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798861092-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.43$). The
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
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
