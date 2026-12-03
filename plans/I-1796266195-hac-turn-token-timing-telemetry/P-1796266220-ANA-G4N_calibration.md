# Plan Calibration Report: P-1796266220-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796266195-hac-turn-token-timing-telemetry/P-1796266220-ANA-G4N.md`](P-1796266220-ANA-G4N.md)
- **Execution ID:** `E-1796266457-ANA-G4N`
- **Execution Branch:** `I-1796266195-hac-turn-token-timing-telemetry/P-1796266220-ANA-G4N/E-1796266457-ANA-G4N/_`
- **Intent Branch:** `I-1796266195-hac-turn-token-timing-telemetry/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T03:28:01.000Z`
- **Evaluated Commit SHA:** `0f598b3df835857fdc5f3514e2b494d1d2f6e408`
- **Base SHA:** `542ff14a8c6a245d68890e0718c39a23317bf3a4`
- **Merge-Base SHA:** `542ff14a8c6a245d68890e0718c39a23317bf3a4`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `542ff14a8c6a245d68890e0718c39a23317bf3a4` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.22`             | `0.61`            | `2.61`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `15.00`            | `12.75`           | `2.25`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.50`             | `3.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `52.86`            | `66.82`           | `13.96`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `52.86`            | `66.82`           | `13.96`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|3.22 - 0.61| = 2.61$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|15.00 - 12.75| = 2.25$
- **Learning Value Error:** $|3.50 - 3.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 3.22 - 15.00 = 52.86$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 0.61 - 12.75 = 66.82$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 3.5 - 0.3 \times 0.61 - 12.75 = 66.82$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +13.96$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.9` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796266220-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 2.25$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
