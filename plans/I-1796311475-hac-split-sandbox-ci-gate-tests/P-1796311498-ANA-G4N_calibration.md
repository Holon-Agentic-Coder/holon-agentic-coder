# Plan Calibration Report: P-1796311498-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796311475-hac-split-sandbox-ci-gate-tests/P-1796311498-ANA-G4N.md`](P-1796311498-ANA-G4N.md)
- **Execution ID:** `E-1796311802-ANA-G4N`
- **Execution Branch:** `I-1796311475-hac-split-sandbox-ci-gate-tests/P-1796311498-ANA-G4N/E-1796311802-ANA-G4N/_`
- **Intent Branch:** `I-1796311475-hac-split-sandbox-ci-gate-tests/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T16:59:38.000Z`
- **Evaluated Commit SHA:** `53c8edfbecfaeeed806402cb33797cebbf1f07e0`
- **Base SHA:** `a2db73ae53cf9928acb3b4269197cc306173b45a`
- **Merge-Base SHA:** `a2db73ae53cf9928acb3b4269197cc306173b45a`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `a2db73ae53cf9928acb3b4269197cc306173b45a` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.87`             | `1.00`            | `0.13`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `2.74`             | `2.98`            | `0.24`                                | High (≤ 1.0)    | Underestimated Risk        |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `35.68`            | `43.31`           | `7.63`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `35.68`            | `43.31`           | `7.63`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.87 - 1.00| = 0.13$
- **Entropy Error:** $|2.74 - 2.98| = 0.24$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.87 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 2.74 - 8.00 = 35.68$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 2.98 - 6.80 = 43.31$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 2.0 - 0.3 \times 2.98 - 6.80 = 43.31$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.63$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `9.8` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796311498-ANA-G4N` executed with minimal error ($p\_success\_error = 0.13$, $cost\_error = 1.20$). The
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
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 2
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 2
