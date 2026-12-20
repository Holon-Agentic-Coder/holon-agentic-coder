# Plan Calibration Report: P-1797806423-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797806333-hac-issue-only-launch-checks/P-1797806423-ANA-G4N.md`](P-1797806423-ANA-G4N.md)
- **Execution ID:** `E-1797806650-ANA-G4N`
- **Execution Branch:** `I-1797806333-hac-issue-only-launch-checks/P-1797806423-ANA-G4N/E-1797806650-ANA-G4N/_`
- **Intent Branch:** `I-1797806333-hac-issue-only-launch-checks/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T23:05:36.000Z`
- **Evaluated Commit SHA:** `6f65b775182e2ccf99113ba94a7ea887a480a337`
- **Base SHA:** `c317c113dcfcd7de1be72e965dc6a5fb2621d5ff`
- **Merge-Base SHA:** `c317c113dcfcd7de1be72e965dc6a5fb2621d5ff`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `c317c113dcfcd7de1be72e965dc6a5fb2621d5ff` with the target
  branch)
- **Actual Tokens:** `289,707`
- **Execution Duration:** `736.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.00`             | `1.11`            | `4.89`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `44.58`            | `44.62`           | `0.04`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `44.58`            | `44.62`           | `0.04`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|6.00 - 1.11| = 4.89$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 50.0 + 0.5 \times 3.5 - 0.3 \times 6.00 - 8.00 + 9.63 = 44.58$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 3.5 - 0.3 \times 1.11 - 6.80 = 44.62$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 3.5 - 0.3 \times 1.11 - 6.80 = 44.62$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.04$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.6` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797806423-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 1.20$). The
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
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
