# Plan Calibration Report: P-1798238578-ANA-G4N

- **Plan Reference:** [`plans/I-1798238518-hac-limit-rule-calibrate/P-1798238578-ANA-G4N.md`](P-1798238578-ANA-G4N.md)
- **Execution ID:** `E-1798238978-ANA-G4N`
- **Execution Branch:** `I-1798238518-hac-limit-rule-calibrate/P-1798238578-ANA-G4N/E-1798238978-ANA-G4N/_`
- **Intent Branch:** `I-1798238518-hac-limit-rule-calibrate/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T04:33:59.000Z`
- **Evaluated Commit SHA:** `6bf2ce6f625502831e15c56d586ac60575db5c9f`
- **Base SHA:** `bd3eafb0b184e64b65f39b7065bbf0d827a34be2`
- **Merge-Base SHA:** `bd3eafb0b184e64b65f39b7065bbf0d827a34be2`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `bd3eafb0b184e64b65f39b7065bbf0d827a34be2` with the target
  branch)
- **Actual Tokens:** `546,285`
- **Execution Duration:** `4769.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `12.00`            | `3.04`            | `8.96`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `58.55`            | `48.84`           | `9.71`                                | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `58.55`            | `48.84`           | `9.71`                                | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|12.00 - 3.04| = 8.96$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 60.0 + 0.5 \times 5.0 - 0.3 \times 12.00 - 15.00 + 27.86 = 58.55$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 5.0 - 0.3 \times 3.04 - 12.75 = 48.84$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 5.0 - 0.3 \times 3.04 - 12.75 = 48.84$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -9.71$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (23 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798238578-ANA-G4N` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 2.25$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `79.3%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/preflight_cooldown.py`
- `apps/sandbox-executor/src/sandbox_executor/calibration_outcome.py`
- `apps/sandbox-executor/tests/test_provider_limit_paths.py`
- `apps/sandbox-executor/tests/flow/stages/test_calibrate.py`
- `apps/sandbox-executor/tests/flow/test_limit_wait.py`
- `apps/sandbox-executor/tests/test_preflight_cooldown.py`

---

## 6. Review Churn

- **Full reviews:** `3`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `4` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 28 changed file(s).

- Changed files checked: 28
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
