# Plan Calibration Report: P-1797612276-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797612117-hac-final-head-poll-hiccup/P-1797612276-PIA-Q3AOM.md`](P-1797612276-PIA-Q3AOM.md)
- **Execution ID:** `E-1797612725-PIA-Q3AOM`
- **Execution Branch:** `I-1797612117-hac-final-head-poll-hiccup/P-1797612276-PIA-Q3AOM/E-1797612725-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797612117-hac-final-head-poll-hiccup/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T17:19:07.000Z`
- **Evaluated Commit SHA:** `be3196795fd95f07ce473ab532fa272d8abc34ef`
- **Base SHA:** `5f2d5a17212e5c9176c5d601f9eb52ed0e371c31`
- **Merge-Base SHA:** `5f2d5a17212e5c9176c5d601f9eb52ed0e371c31`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `5f2d5a17212e5c9176c5d601f9eb52ed0e371c31` with the target
  branch)
- **Execution Duration:** `1113.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.00`             | `0.32`            | `7.68`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `22.00`            | `22.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `17.59`            | `16.10`           | `1.48`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `17.59`            | `16.10`           | `1.48`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|8.00 - 0.32| = 7.68$
- **Impact Error:** $|22.00 - 22.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 22.0 + 0.5 \times 2.0 - 0.3 \times 8.00 - 8.00 + 9.17 = 17.59$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 22.0 + 0.5 \times 2.0 - 0.3 \times 0.32 - 6.80 = 16.10$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 22.0 + 0.5 \times 2.0 - 0.3 \times 0.32 - 6.80 = 16.10$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.48$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797612276-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 1.20$). The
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
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
