# Plan Calibration Report: P-1797543020-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797542990-hac-reviewer-transient-retry/P-1797543020-PIA-Q3AOM.md`](P-1797543020-PIA-Q3AOM.md)
- **Execution ID:** `E-1797543238-PIA-Q3AOM`
- **Execution Branch:** `I-1797542990-hac-reviewer-transient-retry/P-1797543020-PIA-Q3AOM/E-1797543238-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797542990-hac-reviewer-transient-retry/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-17T22:07:27.000Z`
- **Evaluated Commit SHA:** `cfa010bb7c68e18b7b9614eff8ee7199ca009f41`
- **Base SHA:** `624e6d50ee641964952758c3270dc58acc2473aa`
- **Merge-Base SHA:** `f39d9b7fc14b73d36c705f805fc28d883f8408bc`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `f39d9b7fc14b73d36c705f805fc28d883f8408bc` with the target
  branch)
- **Execution Duration:** `1465.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.20`             | `0.77`            | `5.43`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `40.00`            | `40.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate            |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `35.67`            | `35.92`           | `0.25`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `35.67`            | `35.92`           | `0.25`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|6.20 - 0.77| = 5.43$
- **Impact Error:** $|40.00 - 40.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 40.0 + 0.5 \times 2.5 - 0.3 \times 6.20 - 6.00 + 8.28 = 35.67$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 40.0 + 0.5 \times 2.5 - 0.3 \times 0.77 - 5.10 = 35.92$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 40.0 + 0.5 \times 2.5 - 0.3 \times 0.77 - 5.10 = 35.92$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.25$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.4` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797543020-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 0.90$). The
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
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
