# Plan Calibration Report: P-1798298477-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798291822-hac-split-ci-test-jobs/P-1798298088-ANA-G4N/P-1798298477-ANA-G4N.md`](P-1798298477-ANA-G4N.md)
- **Execution ID:** `E-1798298885-ANA-G4N`
- **Execution Branch:**
  `I-1798291822-hac-split-ci-test-jobs/P-1798298088-ANA-G4N/P-1798298477-ANA-G4N/E-1798298885-ANA-G4N/_`
- **Intent Branch:** `I-1798291822-hac-split-ci-test-jobs/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-6`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-27T06:52:16.000Z`
- **Evaluated Commit SHA:** `31dd68e96e9aba1dc7f94153627a34c85363486b`
- **Base SHA:** `9539c37c9685ee49ed05d6bbdfe122aec9441073`
- **Merge-Base SHA:** `9539c37c9685ee49ed05d6bbdfe122aec9441073`
- **Merged Commits:** `7`
- **Patch Size Base:** `target_merge_base` (merge-base `9539c37c9685ee49ed05d6bbdfe122aec9441073` with the target
  branch)
- **Actual Tokens:** `197,419`
- **Execution Duration:** `2488.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `9.53`             | `3.04`            | `6.49`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `87.00`            | `87.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `17.50`            | `14.88`           | `2.62`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `75.94`            | `73.21`           | `2.73`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `75.94`            | `73.21`           | `2.73`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|9.53 - 3.04| = 6.49$
- **Impact Error:** $|87.00 - 87.00| = 0.00$
- **Cost Error:** $|17.50 - 14.88| = 2.62$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 87.0 + 0.5 \times 4.0 - 0.3 \times 9.53 - 17.50 + 22.96 = 75.94$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 87.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 14.88 = 73.21$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 87.0 + 0.5 \times 4.0 - 0.3 \times 3.04 - 14.88 = 73.21$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -2.73$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (18 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798298477-ANA-G4N` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 2.62$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `72.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `scripts/ci_timing_record.py`
- `.github/workflows/test-unit.yml`
- `apps/sandbox-executor/tests/test_required_check_names.py`
- `scripts/ci_bookkeeping_gate.py`
- `apps/sandbox-executor/tests/test_ci_bookkeeping_wiring.py`
- `.github/workflows/test-stress.yml`
- `apps/sandbox-executor/tests/test_stress_workflow.py`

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
comment(s) across 24 changed file(s).

- Changed files checked: 24
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
