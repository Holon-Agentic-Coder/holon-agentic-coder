# Plan Calibration Report: P-1796734308-ANA-G4N

- **Plan Reference:** [`plans/I-1796734279-hac-devhost-prettier-pin/P-1796734308-ANA-G4N.md`](P-1796734308-ANA-G4N.md)
- **Execution ID:** `E-1796735776-CLA-CF5.2`
- **Execution Branch:** `I-1796734279-hac-devhost-prettier-pin/P-1796734308-ANA-G4N/E-1796735776-CLA-CF5.2/_`
- **Intent Branch:** `I-1796734279-hac-devhost-prettier-pin/_`
- **Evaluating Agent:** `claude-agent/claude-fable-5-2`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-08T14:44:24.000Z`
- **Evaluated Commit SHA:** `ed2c7cddd198dee5a4783bd15396143749f64682`
- **Base SHA:** `9c1488973abcfac7730da94c2e8b8743e1a1d285`
- **Merge-Base SHA:** `9c1488973abcfac7730da94c2e8b8743e1a1d285`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `4,162,612`
- **Execution Duration:** `1170.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.80`             | `2.20`            | `5.60`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `84.00`            | `84.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `14.00`            | `11.90`           | `2.10`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `72.65`            | `72.69`           | `0.04`                                | High            | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `72.65`            | `72.69`           | `0.04`                                | High            | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|7.80 - 2.20| = 5.60$
- **Impact Error:** $|84.00 - 84.00| = 0.00$
- **Cost Error:** $|14.00 - 11.90| = 2.10$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 84.0 + 0.5 \times 2.5 - 0.3 \times 7.80 - 14.00 + 12.14 = 72.65$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 84.0 + 0.5 \times 2.5 - 0.3 \times 2.20 - 11.90 = 72.69$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 84.0 + 0.5 \times 2.5 - 0.3 \times 2.20 - 11.90 = 72.69$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +0.04$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `7.2` (17 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796734308-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 2.10$). The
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
- **Scoped reviews:** `2`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 22 changed file(s).

- Changed files checked: 22
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
