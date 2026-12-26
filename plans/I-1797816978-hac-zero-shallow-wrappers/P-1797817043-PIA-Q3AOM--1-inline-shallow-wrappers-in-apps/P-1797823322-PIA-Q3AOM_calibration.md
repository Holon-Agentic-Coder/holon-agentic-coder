# Plan Calibration Report: P-1797823322-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797816978-hac-zero-shallow-wrappers/P-1797817043-PIA-Q3AOM--1-inline-shallow-wrappers-in-apps/P-1797823322-PIA-Q3AOM.md`](P-1797823322-PIA-Q3AOM.md)
- **Execution ID:** `E-1797823541-PIA-Q3AOM`
- **Execution Branch:**
  `I-1797816978-hac-zero-shallow-wrappers/P-1797817043-PIA-Q3AOM--1-inline-shallow-wrappers-in-apps/P-1797823322-PIA-Q3AOM/E-1797823541-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797816978-hac-zero-shallow-wrappers/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-21T04:00:30.000Z`
- **Evaluated Commit SHA:** `4967d570348bce8c445e5704f8c01431e0ceaaf7`
- **Base SHA:** `b87cacbe6a96ad82a5fc12d6690acbd6d4428d01`
- **Merge-Base SHA:** `b87cacbe6a96ad82a5fc12d6690acbd6d4428d01`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `654.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.60`             | `3.04`            | `4.56`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `26.00`            | `22.10`           | `3.90`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `31.30`            | `38.74`           | `7.45`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `31.30`            | `38.74`           | `7.45`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|7.60 - 3.04| = 4.56$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|26.00 - 22.10| = 3.90$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 7.60 - 26.00 + 11.03 = 31.30$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 22.10 = 38.74$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 3.04 - 22.10 = 38.74$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.45$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (48 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797823322-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 3.90$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `96.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/calibration/actual.py`
- `apps/sandbox-executor/tests/test_proportional_ev.py`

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
comment(s) across 52 changed file(s).

- Changed files checked: 52
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
