# Plan Calibration Report: P-1797554273-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797554239-hac-hygiene-native-steps/P-1797554273-PIA-Q3AOM.md`](P-1797554273-PIA-Q3AOM.md)
- **Execution ID:** `E-1797555401-PIA-Q3AOM`
- **Execution Branch:** `I-1797554239-hac-hygiene-native-steps/P-1797554273-PIA-Q3AOM/E-1797555401-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797554239-hac-hygiene-native-steps/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T02:39:07.000Z`
- **Evaluated Commit SHA:** `7761b4783040de72f281cf5acc9ac8bb3b0ccdc3`
- **Base SHA:** `6febbd2a096b0b17259fdcb16cdbad6bb71c5edb`
- **Merge-Base SHA:** `f0f7afe3c5a7fe7d306b402101f039457c696d86`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `f0f7afe3c5a7fe7d306b402101f039457c696d86` with the target
  branch)
- **Execution Duration:** `2482.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.78`             | `1.00`            | `0.22`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.60`             | `0.86`            | `7.74`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `48.00`            | `48.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `29.18`            | `36.49`           | `7.32`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `29.18`            | `36.49`           | `7.32`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.78 - 1.00| = 0.22$
- **Entropy Error:** $|8.60 - 0.86| = 7.74$
- **Impact Error:** $|48.00 - 48.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.78 \times 48.0 + 0.5 \times 3.0 - 0.3 \times 8.60 - 15.00 + 7.82 = 29.18$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 48.0 + 0.5 \times 3.0 - 0.3 \times 0.86 - 12.75 = 36.49$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 48.0 + 0.5 \times 3.0 - 0.3 \times 0.86 - 12.75 = 36.49$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.32$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.7` (8 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797554273-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.22$, $cost\_error = 2.25$). The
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
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `3` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 13 changed file(s).

- Changed files checked: 13
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
