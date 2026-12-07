# Plan Calibration Report: P-1796631551-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796630718-hac-resolver-quota-step-down/P-1796631551-ANA-G4N.md`](P-1796631551-ANA-G4N.md)
- **Execution ID:** `E-1796631954-ANA-G4N`
- **Execution Branch:** `I-1796630718-hac-resolver-quota-step-down/P-1796631551-ANA-G4N/E-1796631954-ANA-G4N/_`
- **Intent Branch:** `I-1796630718-hac-resolver-quota-step-down/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T09:39:51.000Z`
- **Evaluated Commit SHA:** `bac90175560489e521c989e98074688075b877ce`
- **Base SHA:** `d417af94f9e9f924d6349735e687691972b32cdc`
- **Merge-Base SHA:** `d417af94f9e9f924d6349735e687691972b32cdc`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `d417af94f9e9f924d6349735e687691972b32cdc` with the target
  branch)
- **Actual Tokens:** `281,238`
- **Execution Duration:** `1209.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.52`             | `0.80`            | `1.72`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `75.00`            | `75.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.00`            | `11.05`           | `1.95`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `62.36`            | `64.96`           | `2.60`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `62.36`            | `64.96`           | `2.60`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|2.52 - 0.80| = 1.72$
- **Impact Error:** $|75.00 - 75.00| = 0.00$
- **Cost Error:** $|13.00 - 11.05| = 1.95$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 75.0 + 0.5 \times 2.5 - 0.3 \times 2.52 - 13.00 + 11.87 = 62.36$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 75.0 + 0.5 \times 2.5 - 0.3 \times 0.80 - 11.05 = 64.96$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 75.0 + 0.5 \times 2.5 - 0.3 \times 0.80 - 11.05 = 64.96$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +2.60$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.5` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796631551-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 1.95$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
