# Plan Calibration Report: P-1797275145-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797271438-hac-checkpoint-telemetry/P-1797275145-PIA-Q3AOM.md`](P-1797275145-PIA-Q3AOM.md)
- **Execution ID:** `E-1797275773-PIA-Q3AOM`
- **Execution Branch:** `I-1797271438-hac-checkpoint-telemetry/P-1797275145-PIA-Q3AOM/E-1797275773-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797271438-hac-checkpoint-telemetry/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-14T20:56:37.000Z`
- **Evaluated Commit SHA:** `3a6da9dd077bb15a773e75b53fe921ae1a4b80c3`
- **Base SHA:** `5c90dfe385b39eece6c2522d6b31f14eb4978e8a`
- **Merge-Base SHA:** `5c90dfe385b39eece6c2522d6b31f14eb4978e8a`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `5c90dfe385b39eece6c2522d6b31f14eb4978e8a` with the target
  branch)
- **Execution Duration:** `4941.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.50`             | `0.91`            | `6.59`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `20.00`            | `20.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.50`             | `6.38`            | `1.12`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `15.49`            | `15.35`           | `0.14`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `15.49`            | `15.35`           | `0.14`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|7.50 - 0.91| = 6.59$
- **Impact Error:** $|20.00 - 20.00| = 0.00$
- **Cost Error:** $|7.50 - 6.38| = 1.12$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 20.0 + 0.5 \times 4.0 - 0.3 \times 7.50 - 7.50 + 5.64 = 15.49$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 20.0 + 0.5 \times 4.0 - 0.3 \times 0.91 - 6.38 = 15.35$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 20.0 + 0.5 \times 4.0 - 0.3 \times 0.91 - 6.38 = 15.35$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.14$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.9` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797275145-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 1.12$). The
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
- **Review iterations:** `1` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
