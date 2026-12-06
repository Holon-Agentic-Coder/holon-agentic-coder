# Plan Calibration Report: P-1796564739-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796564715-hac-fix-stage5-test-ttl-date/P-1796564739-ANA-G4N.md`](P-1796564739-ANA-G4N.md)
- **Execution ID:** `E-1796564962-ANA-G4N`
- **Execution Branch:** `I-1796564715-hac-fix-stage5-test-ttl-date/P-1796564739-ANA-G4N/E-1796564962-ANA-G4N/_`
- **Intent Branch:** `I-1796564715-hac-fix-stage5-test-ttl-date/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-06T14:06:44.000Z`
- **Evaluated Commit SHA:** `1125737fedecbe53622f4df64ea4c3f6302ee4d9`
- **Base SHA:** `ad6bd2e9cb60ac6263029a6c80ed08e4fe85cea8`
- **Merge-Base SHA:** `ad6bd2e9cb60ac6263029a6c80ed08e4fe85cea8`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.95`             | `1.00`            | `0.05`                                | High (≤ 0.05)   | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `0.49`             | `0.13`            | `0.36`                                | High (≤ 1.0)    | Overestimated Risk         |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `72.35`            | `78.06`           | `5.71`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `72.35`            | `78.06`           | `5.71`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.95 - 1.00| = 0.05$
- **Entropy Error:** $|0.49 - 0.13| = 0.36$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.95 \times 85.0 + 0.5 \times 1.5 - 0.3 \times 0.49 - 9.00 = 72.35$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 1.5 - 0.3 \times 0.13 - 7.65 = 78.06$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 1.5 - 0.3 \times 0.13 - 7.65 = 78.06$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +5.71$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.3` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796564739-ANA-G4N` executed with minimal error ($p\_success\_error = 0.05$, $cost\_error = 1.35$). The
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

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 1 docstring(s) and removed 0
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 1
- Removed comments (not '# why:'): 0
