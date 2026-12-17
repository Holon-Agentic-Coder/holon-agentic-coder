# Plan Calibration Report: P-1797545358-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797545330-hac-promote-insert-by-instant/P-1797545358-PIA-Q3AOM.md`](P-1797545358-PIA-Q3AOM.md)
- **Execution ID:** `E-1797545851-PIA-Q3AOM`
- **Execution Branch:** `I-1797545330-hac-promote-insert-by-instant/P-1797545358-PIA-Q3AOM/E-1797545851-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797545330-hac-promote-insert-by-instant/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T23:10:39.000Z`
- **Evaluated Commit SHA:** `fb0e80b9795e224fb838f22cb17977abb73b58ed`
- **Base SHA:** `257eb58bec8bb34226a6e458021197b83bd3e4f0`
- **Merge-Base SHA:** `bb0f0f0a786343011e99fd6e3a83e7935730618b`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `bb0f0f0a786343011e99fd6e3a83e7935730618b` with the target
  branch)
- **Execution Duration:** `1787.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.00`             | `0.96`            | `5.04`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `20.00`            | `20.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.00`            | `10.20`           | `1.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `12.62`            | `11.51`           | `1.11`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `12.62`            | `11.51`           | `1.11`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|6.00 - 0.96| = 5.04$
- **Impact Error:** $|20.00 - 20.00| = 0.00$
- **Cost Error:** $|12.00 - 10.20| = 1.80$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 20.0 + 0.5 \times 4.0 - 0.3 \times 6.00 - 12.00 + 7.42 = 12.62$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 20.0 + 0.5 \times 4.0 - 0.3 \times 0.96 - 10.20 = 11.51$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 20.0 + 0.5 \times 4.0 - 0.3 \times 0.96 - 10.20 = 11.51$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.11$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.1` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797545358-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.80$). The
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
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
