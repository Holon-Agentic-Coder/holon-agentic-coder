# Plan Calibration Report: P-1798276323-ANA-G4N

- **Plan Reference:** [`plans/I-1798276269-hac-git-retry-longer-wait/P-1798276323-ANA-G4N.md`](P-1798276323-ANA-G4N.md)
- **Execution ID:** `E-1798276612-ANA-G4N`
- **Execution Branch:** `I-1798276269-hac-git-retry-longer-wait/P-1798276323-ANA-G4N/E-1798276612-ANA-G4N/_`
- **Intent Branch:** `I-1798276269-hac-git-retry-longer-wait/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T13:29:01.000Z`
- **Evaluated Commit SHA:** `80de5b17a9b4db7f52d92737b2eb47563b370525`
- **Base SHA:** `376ce02ad52957c1eefbf2d740330d740798022f`
- **Merge-Base SHA:** `133d27241e80917023718788b184e5a75af9f80c`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `133d27241e80917023718788b184e5a75af9f80c` with the target
  branch)
- **Actual Tokens:** `273,708`
- **Execution Duration:** `904.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.68`             | `1.00`            | `0.32`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `9.40`             | `3.04`            | `6.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `21.50`            | `18.27`           | `3.23`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `65.81`            | `73.07`           | `7.26`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `65.81`            | `73.07`           | `7.26`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.68 - 1.00| = 0.32$
- **Entropy Error:** $|9.40 - 3.04| = 6.36$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|21.50 - 18.27| = 3.23$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.68 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 9.40 - 21.50 + 26.68 = 65.81$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 18.27 = 73.07$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.04 - 18.27 = 73.07$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.26$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (20 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798276323-ANA-G4N` executed with minimal error ($p\_success\_error = 0.32$, $cost\_error = 3.23$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `90.9%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/test_git_object_retry_real_git.py`
- `apps/sandbox-executor/src/sandbox_executor/flow/review/loop_resolver_step.py`

---

## 6. Review Churn

- **Full reviews:** `2`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 26 changed file(s).

- Changed files checked: 26
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
