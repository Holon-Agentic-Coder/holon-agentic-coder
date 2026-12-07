# Plan Calibration Report: P-1796636117-ANA-G4N

- **Plan Reference:** [`plans/I-1796636009-hac-ratchet-refusal-labels/P-1796636117-ANA-G4N.md`](P-1796636117-ANA-G4N.md)
- **Execution ID:** `E-1796636467-ANA-G4N`
- **Execution Branch:** `I-1796636009-hac-ratchet-refusal-labels/P-1796636117-ANA-G4N/E-1796636467-ANA-G4N/_`
- **Intent Branch:** `I-1796636009-hac-ratchet-refusal-labels/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T10:31:57.000Z`
- **Evaluated Commit SHA:** `65f0693d870ed7b091f23eff6e5caf0da24e0ffd`
- **Base SHA:** `98aa040906a7ccbf03ca8916bf5399be3935ddab`
- **Merge-Base SHA:** `98aa040906a7ccbf03ca8916bf5399be3935ddab`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `98aa040906a7ccbf03ca8916bf5399be3935ddab` with the target
  branch)
- **Actual Tokens:** `121,682`
- **Execution Duration:** `881.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.20`             | `0.70`            | `3.50`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `55.00`            | `55.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.00`             | `5.95`            | `1.05`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `50.16`            | `50.84`           | `0.68`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `50.16`            | `50.84`           | `0.68`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|4.20 - 0.70| = 3.50$
- **Impact Error:** $|55.00 - 55.00| = 0.00$
- **Cost Error:** $|7.00 - 5.95| = 1.05$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 4.20 - 7.00 + 11.87 = 50.16$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 0.70 - 5.95 = 50.84$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 55.0 + 0.5 \times 4.0 - 0.3 \times 0.70 - 5.95 = 50.84$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.68$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.2` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796636117-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 1.05$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
