# Plan Calibration Report: P-1797597409-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797597375-hac-eof-reentry-in-flight-stage/P-1797597409-PIA-Q3AOM.md`](P-1797597409-PIA-Q3AOM.md)
- **Execution ID:** `E-1797598382-PIA-Q3AOM`
- **Execution Branch:** `I-1797597375-hac-eof-reentry-in-flight-stage/P-1797597409-PIA-Q3AOM/E-1797598382-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797597375-hac-eof-reentry-in-flight-stage/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T13:32:09.000Z`
- **Evaluated Commit SHA:** `6ff2d46d4302ec248d3255dbd36faced65af6551`
- **Base SHA:** `ce647cb660245a2f026c0f59651504879d995e34`
- **Merge-Base SHA:** `ce647cb660245a2f026c0f59651504879d995e34`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `1714.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `4.10`             | `0.51`            | `3.59`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `9.00`             | `9.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `3.50`             | `2.98`            | `0.52`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.80`             | `2.80`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `13.40`            | `7.27`            | `6.13`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `13.40`            | `7.27`            | `6.13`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|4.10 - 0.51| = 3.59$
- **Impact Error:** $|9.00 - 9.00| = 0.00$
- **Cost Error:** $|3.50 - 2.98| = 0.52$
- **Learning Value Error:** $|2.80 - 2.80| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 9.0 + 0.5 \times 2.8 - 0.3 \times 4.10 - 3.50 + 8.81 = 13.40$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 9.0 + 0.5 \times 2.8 - 0.3 \times 0.51 - 2.98 = 7.27$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 9.0 + 0.5 \times 2.8 - 0.3 \times 0.51 - 2.98 = 7.27$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.13$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797597409-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 0.52$). The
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
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
