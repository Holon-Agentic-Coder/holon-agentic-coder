# Plan Calibration Report: P-1796353535-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796353513-hac-antigravity-token-usage/P-1796353535-ANA-G4N.md`](P-1796353535-ANA-G4N.md)
- **Execution ID:** `E-1796354213-CLA-CO5.5`
- **Execution Branch:** `I-1796353513-hac-antigravity-token-usage/P-1796353535-ANA-G4N/E-1796354213-CLA-CO5.5/_`
- **Intent Branch:** `I-1796353513-hac-antigravity-token-usage/_`
- **Evaluating Agent:** `claude-agent/claude-opus-5-5`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-04T05:46:26.000Z`
- **Evaluated Commit SHA:** `9919ed91efed0049ad844eef26195901ca4f41ae`
- **Base SHA:** `6e62edc5eba6d245220972bed0fde310f7bf4126`
- **Merge-Base SHA:** `6e62edc5eba6d245220972bed0fde310f7bf4126`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `6e62edc5eba6d245220972bed0fde310f7bf4126` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.10`             | `1.06`            | `4.04`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `60.52`            | `72.03`           | `11.51`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `60.52`            | `72.03`           | `11.51`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|5.10 - 1.06| = 4.04$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 5.10 - 14.00 = 60.52$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 1.06 - 11.90 = 72.03$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 4.5 - 0.3 \times 1.06 - 11.90 = 72.03$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +11.51$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.4` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796353535-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 2.10$). The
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

- **Full reviews:** `2`
- **Scoped reviews:** `2`
- **Approval carry-overs:** `2`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
