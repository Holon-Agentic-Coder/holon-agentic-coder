# Plan Calibration Report: P-1797691324-ANA-G4N

- **Plan Reference:** [`plans/I-1797690889-hac-host-full-suite-limit/P-1797691324-ANA-G4N.md`](P-1797691324-ANA-G4N.md)
- **Execution ID:** `E-1797691537-ANA-G4N`
- **Execution Branch:** `I-1797690889-hac-host-full-suite-limit/P-1797691324-ANA-G4N/E-1797691537-ANA-G4N/_`
- **Intent Branch:** `I-1797690889-hac-host-full-suite-limit/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-19T15:22:45.000Z`
- **Evaluated Commit SHA:** `48c19d6d264879a04d885b03e1a68e77c850118e`
- **Base SHA:** `51316595340e11740503d5cdac2548b6e977754f`
- **Merge-Base SHA:** `51316595340e11740503d5cdac2548b6e977754f`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `117,256`
- **Execution Duration:** `1497.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `5.80`             | `0.84`            | `4.96`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `22.00`            | `22.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `24.11`            | `17.90`           | `6.21`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `24.11`            | `17.90`           | `6.21`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|5.80 - 0.84| = 4.96$
- **Impact Error:** $|22.00 - 22.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 22.0 + 0.5 \times 2.5 - 0.3 \times 5.80 - 6.00 + 10.80 = 24.11$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 22.0 + 0.5 \times 2.5 - 0.3 \times 0.84 - 5.10 = 17.90$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 22.0 + 0.5 \times 2.5 - 0.3 \times 0.84 - 5.10 = 17.90$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.21$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `2.7` (8 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797691324-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 0.90$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `88.9%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/entrypoint/test_slots.py`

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
comment(s) across 13 changed file(s).

- Changed files checked: 13
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
