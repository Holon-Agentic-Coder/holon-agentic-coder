# Plan Calibration Report: P-1796659465-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796659436-hac-stage5-merged-pr-fetch-guard/P-1796659465-ANA-G4N.md`](P-1796659465-ANA-G4N.md)
- **Execution ID:** `E-1796659770-ANA-G4N`
- **Execution Branch:** `I-1796659436-hac-stage5-merged-pr-fetch-guard/P-1796659465-ANA-G4N/E-1796659770-ANA-G4N/_`
- **Intent Branch:** `I-1796659436-hac-stage5-merged-pr-fetch-guard/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T17:42:05.000Z`
- **Evaluated Commit SHA:** `cd4a3a0d508514d8f10142f810db3850dcaa8b1b`
- **Base SHA:** `12b033d38ef8348fbe88f134aeef0290a844304a`
- **Merge-Base SHA:** `12b033d38ef8348fbe88f134aeef0290a844304a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `159,512`
- **Execution Duration:** `1233.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.50`             | `0.53`            | `2.97`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `90.00`            | `90.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `12.00`            | `10.20`           | `1.80`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `71.94`            | `81.89`           | `9.95`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `71.94`            | `81.89`           | `9.95`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|3.50 - 0.53| = 2.97$
- **Impact Error:** $|90.00 - 90.00| = 0.00$
- **Cost Error:** $|12.00 - 10.20| = 1.80$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 3.50 - 12.00 + 9.84 = 71.94$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 0.53 - 10.20 = 81.89$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 90.0 + 0.5 \times 4.5 - 0.3 \times 0.53 - 10.20 = 81.89$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +9.95$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796659465-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 1.80$). The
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
- **Pipeline reruns:** `1`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `1`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
