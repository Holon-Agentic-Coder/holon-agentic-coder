# Plan Calibration Report: P-1798259054-ANA-G4N

- **Plan Reference:** [`plans/I-1798258998-hac-agy-event-sample/P-1798259054-ANA-G4N.md`](P-1798259054-ANA-G4N.md)
- **Execution ID:** `E-1798259279-ANA-G4N`
- **Execution Branch:** `I-1798258998-hac-agy-event-sample/P-1798259054-ANA-G4N/E-1798259279-ANA-G4N/_`
- **Intent Branch:** `I-1798258998-hac-agy-event-sample/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T05:20:04.000Z`
- **Evaluated Commit SHA:** `0c9a980f97aefc105a98b77f8c4c034d6555eaa1`
- **Base SHA:** `9eba01b78666552b2bcc52ed6b4f8fb342b66395`
- **Merge-Base SHA:** `9eba01b78666552b2bcc52ed6b4f8fb342b66395`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `133,870`
- **Execution Duration:** `2136.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.68`             | `1.15`            | `3.53`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `17.00`            | `14.45`           | `2.55`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `74.95`            | `62.46`           | `12.49`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `74.95`            | `62.46`           | `12.49`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|4.68 - 1.15| = 3.53$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|17.00 - 14.45| = 2.55$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 4.68 - 17.00 + 27.35 = 74.95$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 1.15 - 14.45 = 62.46$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 4.5 - 0.3 \times 1.15 - 14.45 = 62.46$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -12.49$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.7` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798259054-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.55$). The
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
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
