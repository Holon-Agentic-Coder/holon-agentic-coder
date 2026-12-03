# Plan Calibration Report: P-1796302218-ANA-G4N

- **Plan Reference:** [`plans/I-1796302194-hac-break-calibration-scc/P-1796302218-ANA-G4N.md`](P-1796302218-ANA-G4N.md)
- **Execution ID:** `E-1796302452-ANA-G4N`
- **Execution Branch:** `I-1796302194-hac-break-calibration-scc/P-1796302218-ANA-G4N/E-1796302452-ANA-G4N/_`
- **Intent Branch:** `I-1796302194-hac-break-calibration-scc/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T14:40:36.000Z`
- **Evaluated Commit SHA:** `2ef03e3dc8463b9a103e3fdb0bcf5b20062a901b`
- **Base SHA:** `ca57b27f076f679a61b9a0fc90c81e9df3377e80`
- **Merge-Base SHA:** `ca57b27f076f679a61b9a0fc90c81e9df3377e80`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `ca57b27f076f679a61b9a0fc90c81e9df3377e80` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.95`             | `1.00`            | `0.05`                                | High (≤ 0.05)   | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.55`             | `0.27`            | `1.28`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `40.03`            | `44.12`           | `4.09`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `40.03`            | `44.12`           | `4.09`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.95 - 1.00| = 0.05$
- **Entropy Error:** $|1.55 - 0.27| = 1.28$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.95 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 1.55 - 8.00 = 40.03$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 0.27 - 6.80 = 44.12$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 0.27 - 6.80 = 44.12$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +4.09$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.8` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796302218-ANA-G4N` executed with minimal error ($p\_success\_error = 0.05$, $cost\_error = 1.20$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
