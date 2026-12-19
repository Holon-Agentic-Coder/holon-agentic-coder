# Plan Calibration Report: P-1797636597-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797636209-hac-timing-red-no-ci-finding/P-1797636597-PIA-Q3AOM.md`](P-1797636597-PIA-Q3AOM.md)
- **Execution ID:** `E-1797636959-PIA-Q3AOM`
- **Execution Branch:** `I-1797636209-hac-timing-red-no-ci-finding/P-1797636597-PIA-Q3AOM/E-1797636959-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797636209-hac-timing-red-no-ci-finding/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-19T00:32:19.000Z`
- **Evaluated Commit SHA:** `d3859bdafd432fcd464f57be049b8f9c7d0a76db`
- **Base SHA:** `6d2719972ecdf356fec78f253455b60b4771f03b`
- **Merge-Base SHA:** `6d2719972ecdf356fec78f253455b60b4771f03b`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `2502.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.40`             | `0.32`            | `7.08`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `58.00`            | `58.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `36.00`            | `30.60`           | `5.40`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `20.96`            | `28.80`           | `7.84`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `20.96`            | `28.80`           | `7.84`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|7.40 - 0.32| = 7.08$
- **Impact Error:** $|58.00 - 58.00| = 0.00$
- **Cost Error:** $|36.00 - 30.60| = 5.40$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 58.0 + 0.5 \times 3.0 - 0.3 \times 7.40 - 36.00 + 10.12 = 20.96$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 58.0 + 0.5 \times 3.0 - 0.3 \times 0.32 - 30.60 = 28.80$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 58.0 + 0.5 \times 3.0 - 0.3 \times 0.32 - 30.60 = 28.80$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.84$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797636597-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 5.40$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `60.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/flow/review/test_ci_cancel_not_finding.py`
- `apps/sandbox-executor/tests/flow/review/test_ci_noise_cancel_routing.py`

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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
