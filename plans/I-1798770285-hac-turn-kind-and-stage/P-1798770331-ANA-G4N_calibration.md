# Plan Calibration Report: P-1798770331-ANA-G4N

- **Plan Reference:** [`plans/I-1798770285-hac-turn-kind-and-stage/P-1798770331-ANA-G4N.md`](P-1798770331-ANA-G4N.md)
- **Execution ID:** `E-1798770596-ANA-G4N`
- **Execution Branch:** `I-1798770285-hac-turn-kind-and-stage/P-1798770331-ANA-G4N/E-1798770596-ANA-G4N/_`
- **Intent Branch:** `I-1798770285-hac-turn-kind-and-stage/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2027-01-01T03:37:46.000Z`
- **Evaluated Commit SHA:** `086366895bde7eabd09cf698bc656c236580962f`
- **Base SHA:** `8186775c800f678a0ff93046b0bdcd17bc42cd8e`
- **Merge-Base SHA:** `6be557341cd34c3577d52915c4959d972c7afda1`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `6be557341cd34c3577d52915c4959d972c7afda1` with the target
  branch)
- **Actual Tokens:** `319,456`
- **Execution Duration:** `1161.5s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.74`             | `1.00`            | `0.26`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.80`             | `2.42`            | `5.38`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.50`             | `5.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `75.66`            | `80.12`           | `4.47`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `75.66`            | `80.12`           | `4.47`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.74 - 1.00| = 0.26$
- **Entropy Error:** $|7.80 - 2.42| = 5.38$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|5.50 - 5.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.74 \times 90.0 + 0.5 \times 5.5 - 0.3 \times 7.80 - 14.00 + 22.65 = 75.66$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 5.5 - 0.3 \times 2.42 - 11.90 = 80.12$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 5.5 - 0.3 \times 2.42 - 11.90 = 80.12$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +4.47$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `7.9` (15 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798770331-ANA-G4N` executed with minimal error ($p\_success\_error = 0.26$, $cost\_error = 2.10$). The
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
comment(s) across 20 changed file(s).

- Changed files checked: 20
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
