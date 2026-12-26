# Plan Calibration Report: P-1798275983-ANA-G4N

- **Plan Reference:** [`plans/I-1798275933-hac-targeted-default/P-1798275983-ANA-G4N.md`](P-1798275983-ANA-G4N.md)
- **Execution ID:** `E-1798276599-ANA-G4N`
- **Execution Branch:** `I-1798275933-hac-targeted-default/P-1798275983-ANA-G4N/E-1798276599-ANA-G4N/_`
- **Intent Branch:** `I-1798275933-hac-targeted-default/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T11:44:35.000Z`
- **Evaluated Commit SHA:** `c68271dd6049d87712ac993b97e320b9b20a2643`
- **Base SHA:** `31eef0d6160c35639fed2310cb6ac523953e36d0`
- **Merge-Base SHA:** `31eef0d6160c35639fed2310cb6ac523953e36d0`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `31eef0d6160c35639fed2310cb6ac523953e36d0` with the target
  branch)
- **Actual Tokens:** `321,799`
- **Execution Duration:** `1146.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.68`             | `1.00`            | `0.32`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `11.00`            | `3.04`            | `7.96`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `73.33`            | `79.94`           | `6.61`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `73.33`            | `79.94`           | `6.61`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.68 - 1.00| = 0.32$
- **Entropy Error:** $|11.00 - 3.04| = 7.96$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.68 \times 90.0 + 0.5 \times 5.5 - 0.3 \times 11.00 - 14.00 + 26.68 = 73.33$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 11.90 = 79.94$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 5.5 - 0.3 \times 3.04 - 11.90 = 79.94$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +6.61$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `10.0` (27 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798275983-ANA-G4N` executed with minimal error ($p\_success\_error = 0.32$, $cost\_error = 2.10$). The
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
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`
- **Review iterations:** `4` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 31 changed file(s).

- Changed files checked: 31
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
