# Plan Calibration Report: P-1797809182-ANA-G4N

- **Plan Reference:** [`plans/I-1797809125-hac-acceptance-dir-tokens/P-1797809182-ANA-G4N.md`](P-1797809182-ANA-G4N.md)
- **Execution ID:** `E-1797809353-ANA-G4N`
- **Execution Branch:** `I-1797809125-hac-acceptance-dir-tokens/P-1797809182-ANA-G4N/E-1797809353-ANA-G4N/_`
- **Intent Branch:** `I-1797809125-hac-acceptance-dir-tokens/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T23:53:43.000Z`
- **Evaluated Commit SHA:** `143549f951a7d4a54ddbb0a441a81b527c197ee9`
- **Base SHA:** `371d5843cc12db7475d9aa1e9259be332764003a`
- **Merge-Base SHA:** `371d5843cc12db7475d9aa1e9259be332764003a`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `371d5843cc12db7475d9aa1e9259be332764003a` with the target
  branch)
- **Actual Tokens:** `110,557`
- **Execution Duration:** `1041.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.82`             | `0.34`            | `1.48`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `22.00`            | `22.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `3.50`             | `2.98`            | `0.52`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `25.97`            | `19.67`           | `6.30`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `25.97`            | `19.67`           | `6.30`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|1.82 - 0.34| = 1.48$
- **Impact Error:** $|22.00 - 22.00| = 0.00$
- **Cost Error:** $|3.50 - 2.98| = 0.52$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 22.0 + 0.5 \times 1.5 - 0.3 \times 1.82 - 3.50 + 9.91 = 25.97$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 22.0 + 0.5 \times 1.5 - 0.3 \times 0.34 - 2.98 = 19.67$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 22.0 + 0.5 \times 1.5 - 0.3 \times 0.34 - 2.98 = 19.67$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.30$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.0` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797809182-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 0.52$). The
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
