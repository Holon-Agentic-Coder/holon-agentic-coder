# Plan Calibration Report: P-1797807817-ANA-G4N

- **Plan Reference:** [`plans/I-1797807764-hac-flow-obs-overhead/P-1797807817-ANA-G4N.md`](P-1797807817-ANA-G4N.md)
- **Execution ID:** `E-1797808015-ANA-G4N`
- **Execution Branch:** `I-1797807764-hac-flow-obs-overhead/P-1797807817-ANA-G4N/E-1797808015-ANA-G4N/_`
- **Intent Branch:** `I-1797807764-hac-flow-obs-overhead/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T23:31:04.000Z`
- **Evaluated Commit SHA:** `fcffbced28b67a84f92aafd35a03fac9efd34e7b`
- **Base SHA:** `8126613254f9f316181e566823fb90714d127de9`
- **Merge-Base SHA:** `7d5bbe79192865a1fa1955e520fe30d65c492940`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `7d5bbe79192865a1fa1955e520fe30d65c492940` with the target
  branch)
- **Actual Tokens:** `171,638`
- **Execution Duration:** `957.1s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.20`             | `1.27`            | `2.93`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `52.00`            | `52.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `42.70`            | `40.97`           | `1.73`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `42.70`            | `40.97`           | `1.73`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|4.20 - 1.27| = 2.93$
- **Impact Error:** $|52.00 - 52.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 52.0 + 0.5 \times 2.5 - 0.3 \times 4.20 - 14.00 + 9.91 = 42.70$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 52.0 + 0.5 \times 2.5 - 0.3 \times 1.27 - 11.90 = 40.97$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 52.0 + 0.5 \times 2.5 - 0.3 \times 1.27 - 11.90 = 40.97$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.73$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.1` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797807817-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 2.10$). The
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
