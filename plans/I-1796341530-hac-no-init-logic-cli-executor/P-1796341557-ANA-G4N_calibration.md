# Plan Calibration Report: P-1796341557-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796341530-hac-no-init-logic-cli-executor/P-1796341557-ANA-G4N.md`](P-1796341557-ANA-G4N.md)
- **Execution ID:** `E-1796341801-ANA-G4N`
- **Execution Branch:** `I-1796341530-hac-no-init-logic-cli-executor/P-1796341557-ANA-G4N/E-1796341801-ANA-G4N/_`
- **Intent Branch:** `I-1796341530-hac-no-init-logic-cli-executor/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-04T00:17:21.000Z`
- **Evaluated Commit SHA:** `a0489691aeb995049a94720e5f9c251a0f0c5a6b`
- **Base SHA:** `849f813d5d8ad2e2b42c16117042dd57937d847c`
- **Merge-Base SHA:** `849f813d5d8ad2e2b42c16117042dd57937d847c`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.20`             | `0.62`            | `2.58`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `25.64`            | `33.91`           | `8.27`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `25.64`            | `33.91`           | `8.27`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|3.20 - 0.62| = 2.58$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 45.0 + 0.5 \times 2.0 - 0.3 \times 3.20 - 14.00 = 25.64$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 2.0 - 0.3 \times 0.62 - 11.90 = 33.91$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 2.0 - 0.3 \times 0.62 - 11.90 = 33.91$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +8.27$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.9` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796341557-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 2.10$). The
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

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 10 changed file(s).

- Changed files checked: 10
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
