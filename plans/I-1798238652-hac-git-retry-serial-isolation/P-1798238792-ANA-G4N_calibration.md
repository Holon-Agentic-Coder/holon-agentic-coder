# Plan Calibration Report: P-1798238792-ANA-G4N

- **Plan Reference:**
  [`plans/I-1798238652-hac-git-retry-serial-isolation/P-1798238792-ANA-G4N.md`](P-1798238792-ANA-G4N.md)
- **Execution ID:** `E-1798239144-ANA-G4N`
- **Execution Branch:** `I-1798238652-hac-git-retry-serial-isolation/P-1798238792-ANA-G4N/E-1798239144-ANA-G4N/_`
- **Intent Branch:** `I-1798238652-hac-git-retry-serial-isolation/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-26T04:42:48.000Z`
- **Evaluated Commit SHA:** `b496ed16cb9cd6ad36dcd876764961f309da5d00`
- **Base SHA:** `bd3eafb0b184e64b65f39b7065bbf0d827a34be2`
- **Merge-Base SHA:** `bd3eafb0b184e64b65f39b7065bbf0d827a34be2`
- **Merged Commits:** `2`
- **Patch Size Base:** `target_merge_base` (merge-base `bd3eafb0b184e64b65f39b7065bbf0d827a34be2` with the target
  branch)
- **Actual Tokens:** `114,023`
- **Execution Duration:** `6889.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.87`             | `1.00`            | `0.13`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.50`             | `1.40`            | `0.10`                                | High (≤ 1.0)    | Overestimated Risk      |
| **Impact**                                         | `11.00`            | `11.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `2.30`             | `1.95`            | `0.35`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.00`             | `1.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `35.17`            | `9.13`            | `26.04`                               | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `35.17`            | `9.13`            | `26.04`                               | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.87 - 1.00| = 0.13$
- **Entropy Error:** $|1.50 - 1.40| = 0.10$
- **Impact Error:** $|11.00 - 11.00| = 0.00$
- **Cost Error:** $|2.30 - 1.95| = 0.35$
- **Learning Value Error:** $|1.00 - 1.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.87 \times 11.0 + 0.5 \times 1.0 - 0.3 \times 1.50 - 2.30 + 27.85 = 35.17$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 11.0 + 0.5 \times 1.0 - 0.3 \times 1.40 - 1.95 = 9.13$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 11.0 + 0.5 \times 1.0 - 0.3 \times 1.40 - 1.95 = 9.13$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -26.04$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.5` (8 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798238792-ANA-G4N` executed with minimal error ($p\_success\_error = 0.13$, $cost\_error = 0.35$). The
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

- **Full reviews:** `3`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `4`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 14 changed file(s).

- Changed files checked: 14
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
