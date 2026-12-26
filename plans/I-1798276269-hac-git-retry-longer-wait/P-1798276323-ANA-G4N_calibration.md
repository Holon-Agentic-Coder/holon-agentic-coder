# Plan Calibration Report: P-1798276323-ANA-G4N

- **Plan Reference:** [`plans/I-1798276269-hac-git-retry-longer-wait/P-1798276323-ANA-G4N.md`](P-1798276323-ANA-G4N.md)
- **Execution ID:** `E-1798276612-ANA-G4N`
- **Execution Branch:** `I-1798276269-hac-git-retry-longer-wait/P-1798276323-ANA-G4N/E-1798276612-ANA-G4N/_`
- **Intent Branch:** `I-1798276269-hac-git-retry-longer-wait/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T10:03:49.000Z`
- **Evaluated Commit SHA:** `3954812390ec7cef9aafbf28fc131b982cc8c88a`
- **Base SHA:** `e19de718392bf6f60dae504b4bb306ac69693159`
- **Merge-Base SHA:** `e19de718392bf6f60dae504b4bb306ac69693159`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `206,810`
- **Execution Duration:** `831.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.74`             | `1.00`            | `0.26`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.50`             | `1.50`            | `4.00`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `72.22`            | `69.65`           | `2.57`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `72.22`            | `69.65`           | `2.57`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.74 - 1.00| = 0.26$
- **Entropy Error:** $|5.50 - 1.50| = 4.00$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.74 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 5.50 - 14.00 + 26.67 = 72.22$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 1.50 - 11.90 = 69.65$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 4.0 - 0.3 \times 1.50 - 11.90 = 69.65$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.57$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.9` (13 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798276323-ANA-G4N` executed with minimal error ($p\_success\_error = 0.26$, $cost\_error = 2.10$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `92.9%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/test_git_object_retry_real_git.py`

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
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 18 changed file(s).

- Changed files checked: 18
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
