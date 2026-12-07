# Plan Calibration Report: P-1796639854-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796639817-hac-inline-shallow-wrappers-s8/P-1796639854-ANA-G4N.md`](P-1796639854-ANA-G4N.md)
- **Execution ID:** `E-1796640588-ANA-G4N`
- **Execution Branch:** `I-1796639817-hac-inline-shallow-wrappers-s8/P-1796639854-ANA-G4N/E-1796640588-ANA-G4N/_`
- **Intent Branch:** `I-1796639817-hac-inline-shallow-wrappers-s8/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T11:15:37.000Z`
- **Evaluated Commit SHA:** `6a6eb2e8445ad6e1032b362d7b17d1ed885e99a6`
- **Base SHA:** `23342503eaadddb1487181c39114268929ed0a71`
- **Merge-Base SHA:** `23342503eaadddb1487181c39114268929ed0a71`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `103,498`
- **Execution Duration:** `844.2s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.92`             | `1.00`            | `0.08`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `2.36`             | `0.51`            | `1.85`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `45.00`            | `45.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `46.99`            | `40.50`           | `6.49`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `46.99`            | `40.50`           | `6.49`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.92 - 1.00| = 0.08$
- **Entropy Error:** $|2.36 - 0.51| = 1.85$
- **Impact Error:** $|45.00 - 45.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.92 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 2.36 - 6.00 + 11.55 = 46.99$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 0.51 - 5.10 = 40.50$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 45.0 + 0.5 \times 1.5 - 0.3 \times 0.51 - 5.10 = 40.50$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -6.49$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.6` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796639854-ANA-G4N` executed with minimal error ($p\_success\_error = 0.08$, $cost\_error = 0.90$). The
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
