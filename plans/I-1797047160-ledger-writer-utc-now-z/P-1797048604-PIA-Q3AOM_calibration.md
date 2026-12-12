# Plan Calibration Report: P-1797048604-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797047160-ledger-writer-utc-now-z/P-1797048604-PIA-Q3AOM.md`](P-1797048604-PIA-Q3AOM.md)
- **Execution ID:** `E-1797048841-PIA-Q3AOM`
- **Execution Branch:** `I-1797047160-ledger-writer-utc-now-z/P-1797048604-PIA-Q3AOM/E-1797048841-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797047160-ledger-writer-utc-now-z/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-12T04:59:22.000Z`
- **Evaluated Commit SHA:** `38974ddcbc544f53eb3c7e975b1b127f3f469213`
- **Base SHA:** `ddc4fe2adad70470a4861cd813d417f141c298a8`
- **Merge-Base SHA:** `ddc4fe2adad70470a4861cd813d417f141c298a8`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `917.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `8.50`             | `2.12`            | `6.38`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `21.00`            | `17.85`           | `3.15`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `44.20`            | `43.26`           | `0.94`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `44.20`            | `43.26`           | `0.94`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|8.50 - 2.12| = 6.38$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|21.00 - 17.85| = 3.15$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 8.50 - 21.00 + 15.00 = 44.20$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 2.12 - 17.85 = 43.26$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 3.5 - 0.3 \times 2.12 - 17.85 = 43.26$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.94$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.9` (25 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797048604-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 3.15$). The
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
comment(s) across 30 changed file(s).

- Changed files checked: 30
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
