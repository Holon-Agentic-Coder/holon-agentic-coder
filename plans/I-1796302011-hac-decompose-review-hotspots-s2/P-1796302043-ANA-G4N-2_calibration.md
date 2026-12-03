# Plan Calibration Report: P-1796302043-ANA-G4N-2

- **Plan Reference:**
  [`plans/I-1796302011-hac-decompose-review-hotspots-s2/P-1796302043-ANA-G4N-2.md`](P-1796302043-ANA-G4N-2.md)
- **Execution ID:** `E-1796302359-ANA-G4N`
- **Execution Branch:** `I-1796302011-hac-decompose-review-hotspots-s2/P-1796302043-ANA-G4N-2/E-1796302359-ANA-G4N/_`
- **Intent Branch:** `I-1796302011-hac-decompose-review-hotspots-s2/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T14:50:01.000Z`
- **Evaluated Commit SHA:** `c8a743d7d7b71c8af6fa340630da55e6ffd04392`
- **Base SHA:** `ca57b27f076f679a61b9a0fc90c81e9df3377e80`
- **Merge-Base SHA:** `ca57b27f076f679a61b9a0fc90c81e9df3377e80`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `ca57b27f076f679a61b9a0fc90c81e9df3377e80` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.60`             | `1.86`            | `5.74`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.20`             | `4.20`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `54.52`            | `70.79`           | `16.27`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `54.52`            | `70.79`           | `16.27`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|7.60 - 1.86| = 5.74$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|4.20 - 4.20| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 82.0 + 0.5 \times 4.2 - 0.3 \times 7.60 - 15.00 = 54.52$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 4.2 - 0.3 \times 1.86 - 12.75 = 70.79$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 4.2 - 0.3 \times 1.86 - 12.75 = 70.79$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +16.27$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.1` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796302043-ANA-G4N-2` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 2.25$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `60.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/flow/test_local_test_finding.py`
- `apps/sandbox-executor/tests/test_review_loop_resolver.py`
- `apps/sandbox-executor/tests/test_review_report.py`
- `apps/sandbox-executor/tests/test_merged_head_ci_gate.py`

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 2 docstring(s) and removed 1
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 2
- Removed comments (not '# why:'): 1
