# Plan Calibration Report: P-1798275983-ANA-G4N

- **Plan Reference:** [`plans/I-1798275933-hac-targeted-default/P-1798275983-ANA-G4N.md`](P-1798275983-ANA-G4N.md)
- **Execution ID:** `E-1798276599-ANA-G4N`
- **Execution Branch:** `I-1798275933-hac-targeted-default/P-1798275983-ANA-G4N/E-1798276599-ANA-G4N/_`
- **Intent Branch:** `I-1798275933-hac-targeted-default/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T22:06:36.000Z`
- **Evaluated Commit SHA:** `fda22e45ff5a91989a3d67956f80ac34411e29e9`
- **Base SHA:** `d23faa5cb5ee2bf9102b0ab058e0556475617ffc`
- **Merge-Base SHA:** `9139d4c7faeb56251936245c0f90aa77c717032e`
- **Merged Commits:** `11`
- **Patch Size Base:** `target_merge_base` (merge-base `9139d4c7faeb56251936245c0f90aa77c717032e` with the target
  branch)
- **Actual Tokens:** `335,097`
- **Execution Duration:** `2009.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.80`             | `1.00`            | `0.20`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.40`             | `3.04`            | `5.36`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `11.50`            | `9.78`            | `1.72`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `68.29`            | `63.06`           | `5.23`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `68.29`            | `63.06`           | `5.23`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.80 - 1.00| = 0.20$
- **Entropy Error:** $|8.40 - 3.04| = 5.36$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|11.50 - 9.78| = 1.72$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.80 \times 72.0 + 0.5 \times 3.5 - 0.3 \times 8.40 - 11.50 + 22.96 = 68.29$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 9.78 = 63.06$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 9.78 = 63.06$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -5.23$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (57 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798275983-ANA-G4N` executed with minimal error ($p\_success\_error = 0.20$, $cost\_error = 1.72$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `89.1%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/flow/github/ci.py`
- `apps/sandbox-executor/tests/flow/test_end_of_flow_sync.py`
- `apps/sandbox-executor/tests/flow/test_conflict_resolver_role.py`
- `apps/sandbox-executor/tests/flow/github/test_ci_head_checks.py`
- `apps/sandbox-executor/tests/test_conflict_resolver_mechanical.py`
- `apps/sandbox-executor/tests/test_calibration_follow_up.py`
- `apps/sandbox-executor/tests/flow/github/fake_github.py`

---

## 6. Review Churn

- **Full reviews:** `9`
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `3`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `5` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 61 changed file(s).

- Changed files checked: 61
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
