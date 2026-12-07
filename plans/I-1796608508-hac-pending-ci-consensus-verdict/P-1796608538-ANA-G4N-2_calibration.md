# Plan Calibration Report: P-1796608538-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1796608508-hac-pending-ci-consensus-verdict/P-1796608538-ANA-G4N-2.md`](P-1796608538-ANA-G4N-2.md)
- **Execution ID:** `E-1796610986-ANA-G4N`
- **Execution Branch:** `I-1796608508-hac-pending-ci-consensus-verdict/P-1796608538-ANA-G4N-2/E-1796610986-ANA-G4N/_`
- **Intent Branch:** `I-1796608508-hac-pending-ci-consensus-verdict/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T03:08:46.000Z`
- **Evaluated Commit SHA:** `67712836ddfee5958a49997f4366105537ba7cc0`
- **Base SHA:** `b5bc21cf93796bf60996bdff94b143da04210c7a`
- **Merge-Base SHA:** `b5bc21cf93796bf60996bdff94b143da04210c7a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.30`             | `1.08`            | `3.22`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.30`             | `4.30`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `56.70`            | `55.03`           | `1.67`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `56.70`            | `55.03`           | `1.67`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|4.30 - 1.08| = 3.22$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|4.30 - 4.30| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 60.0 + 0.5 \times 4.3 - 0.3 \times 4.30 - 8.00 + 12.84 = 56.70$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 4.3 - 0.3 \times 1.08 - 6.80 = 55.03$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 4.3 - 0.3 \times 1.08 - 6.80 = 55.03$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.67$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.5` (11 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796608538-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.20$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 16 changed file(s).

- Changed files checked: 16
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
