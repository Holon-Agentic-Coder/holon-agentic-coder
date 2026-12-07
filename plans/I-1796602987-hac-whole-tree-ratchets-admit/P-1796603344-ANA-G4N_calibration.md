# Plan Calibration Report: P-1796603344-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796602987-hac-whole-tree-ratchets-admit/P-1796603344-ANA-G4N.md`](P-1796603344-ANA-G4N.md)
- **Execution ID:** `E-1796603657-ANA-G4N`
- **Execution Branch:** `I-1796602987-hac-whole-tree-ratchets-admit/P-1796603344-ANA-G4N/E-1796603657-ANA-G4N/_`
- **Intent Branch:** `I-1796602987-hac-whole-tree-ratchets-admit/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T01:36:30.000Z`
- **Evaluated Commit SHA:** `96cd2b4870496e827133d312541035bfeb9d8dea`
- **Base SHA:** `f8ac0a92ee3602c2a525b06185cdfb640f8bbd66`
- **Merge-Base SHA:** `f8ac0a92ee3602c2a525b06185cdfb640f8bbd66`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `f8ac0a92ee3602c2a525b06185cdfb640f8bbd66` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.80`             | `1.45`            | `4.35`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `88.00`            | `88.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.50`            | `11.47`           | `2.03`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `71.13`            | `78.34`           | `7.21`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `71.13`            | `78.34`           | `7.21`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|5.80 - 1.45| = 4.35$
- **Impact Error:** $|88.00 - 88.00| = 0.00$
- **Cost Error:** $|13.50 - 11.47| = 2.03$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 88.0 + 0.5 \times 4.5 - 0.3 \times 5.80 - 13.50 + 12.84 = 71.13$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 88.0 + 0.5 \times 4.5 - 0.3 \times 1.45 - 11.47 = 78.34$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 88.0 + 0.5 \times 4.5 - 0.3 \times 1.45 - 11.47 = 78.34$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.21$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.7` (7 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796603344-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 2.03$). The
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
comment(s) across 12 changed file(s).

- Changed files checked: 12
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
