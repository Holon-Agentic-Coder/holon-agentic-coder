# Plan Calibration Report: P-1796322543-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796322518-hac-pytest-migrate-unittest-b9/P-1796322543-ANA-G4N.md`](P-1796322543-ANA-G4N.md)
- **Execution ID:** `E-1796322936-ANA-G4N`
- **Execution Branch:** `I-1796322518-hac-pytest-migrate-unittest-b9/P-1796322543-ANA-G4N/E-1796322936-ANA-G4N/_`
- **Intent Branch:** `I-1796322518-hac-pytest-migrate-unittest-b9/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T19:35:51.000Z`
- **Evaluated Commit SHA:** `061f4d73d217a97407bf1f50ef68db0299ef3958`
- **Base SHA:** `927881e75f5a760bca5c13ce464effe984e37cf3`
- **Merge-Base SHA:** `927881e75f5a760bca5c13ce464effe984e37cf3`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.83`             | `1.00`            | `0.17`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `4.63`             | `1.85`            | `2.78`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `60.00`            | `60.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `7.00`             | `5.95`            | `1.05`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `42.16`            | `54.25`           | `12.09`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `42.16`            | `54.25`           | `12.09`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.83 - 1.00| = 0.17$
- **Entropy Error:** $|4.63 - 1.85| = 2.78$
- **Impact Error:** $|60.00 - 60.00| = 0.00$
- **Cost Error:** $|7.00 - 5.95| = 1.05$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.83 \times 60.0 + 0.5 \times 1.5 - 0.3 \times 4.63 - 7.00 = 42.16$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 60.0 + 0.5 \times 1.5 - 0.3 \times 1.85 - 5.95 = 54.25$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 60.0 + 0.5 \times 1.5 - 0.3 \times 1.85 - 5.95 = 54.25$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +12.09$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.0` (10 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796322543-ANA-G4N` executed with minimal error ($p\_success\_error = 0.17$, $cost\_error = 1.05$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 2 docstring(s) and removed 1
comment(s) across 15 changed file(s).

- Changed files checked: 15
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 2
- Removed comments (not '# why:'): 1
