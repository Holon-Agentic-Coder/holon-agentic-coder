# Plan Calibration Report: P-1797597413-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797597380-hac-local-llm-opt-in-preflight/P-1797597413-PIA-Q3AOM.md`](P-1797597413-PIA-Q3AOM.md)
- **Execution ID:** `E-1797598063-PIA-Q3AOM`
- **Execution Branch:** `I-1797597380-hac-local-llm-opt-in-preflight/P-1797597413-PIA-Q3AOM/E-1797598063-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797597380-hac-local-llm-opt-in-preflight/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T13:24:32.000Z`
- **Evaluated Commit SHA:** `88357111f5dd8aaa818281901566de1608fc835e`
- **Base SHA:** `5c5487acc532d8333ad57bca72169faef6a7c847`
- **Merge-Base SHA:** `5c5487acc532d8333ad57bca72169faef6a7c847`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1702.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.20`             | `0.49`            | `5.71`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `12.50`            | `12.50`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `41.91`            | `47.70`           | `5.80`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `41.91`            | `47.70`           | `5.80`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|6.20 - 0.49| = 5.71$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|12.50 - 12.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 62.0 + 0.5 \times 12.5 - 0.3 \times 6.20 - 24.00 + 8.81 = 41.91$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 12.5 - 0.3 \times 0.49 - 20.40 = 47.70$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 12.5 - 0.3 \times 0.49 - 20.40 = 47.70$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.80$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.5` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797597413-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 3.60$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `66.7%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/test_preflight.py`
- `apps/sandbox-executor/tests/test_preflight_outage.py`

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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
