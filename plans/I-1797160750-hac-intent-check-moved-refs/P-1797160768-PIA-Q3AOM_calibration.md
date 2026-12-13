# Plan Calibration Report: P-1797160768-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797160750-hac-intent-check-moved-refs/P-1797160768-PIA-Q3AOM.md`](P-1797160768-PIA-Q3AOM.md)
- **Execution ID:** `E-1797161059-PIA-Q3AOM`
- **Execution Branch:** `I-1797160750-hac-intent-check-moved-refs/P-1797160768-PIA-Q3AOM/E-1797161059-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797160750-hac-intent-check-moved-refs/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-13T12:23:53.000Z`
- **Evaluated Commit SHA:** `bbb7aeff6e61b9f7fa78d64d4efe3527864a3b80`
- **Base SHA:** `ea2e94202f4d2114ebe0c83fd7121fca1d346ce0`
- **Merge-Base SHA:** `ea2e94202f4d2114ebe0c83fd7121fca1d346ce0`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `ea2e94202f4d2114ebe0c83fd7121fca1d346ce0` with the target
  branch)
- **Execution Duration:** `1803.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `6.40`             | `1.16`            | `5.24`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `2.50`             | `2.12`            | `0.38`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `45.70`            | `39.03`           | `6.67`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `45.70`            | `39.03`           | `6.67`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|6.40 - 1.16| = 5.24$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|2.50 - 2.12| = 0.38$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 40.0 + 0.5 \times 3.0 - 0.3 \times 6.40 - 2.50 + 14.62 = 45.70$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 3.0 - 0.3 \times 1.16 - 2.12 = 39.03$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 3.0 - 0.3 \times 1.16 - 2.12 = 39.03$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.67$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.7` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797160768-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 0.38$). The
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
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `4`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
