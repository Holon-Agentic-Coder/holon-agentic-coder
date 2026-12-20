# Plan Calibration Report: P-1797787826-ANA-G4N

- **Plan Reference:**
  [`plans/I-1797787491-hac-draft-writable-paths-resolve/P-1797787826-ANA-G4N.md`](P-1797787826-ANA-G4N.md)
- **Execution ID:** `E-1797788045-ANA-G4N`
- **Execution Branch:** `I-1797787491-hac-draft-writable-paths-resolve/P-1797787826-ANA-G4N/E-1797788045-ANA-G4N/_`
- **Intent Branch:** `I-1797787491-hac-draft-writable-paths-resolve/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T18:11:10.000Z`
- **Evaluated Commit SHA:** `72d6e06b29684f7244f4fa54abe16e281b1a2e01`
- **Base SHA:** `da3a222a6e30782334de3576f112d3fe6738f00a`
- **Merge-Base SHA:** `da3a222a6e30782334de3576f112d3fe6738f00a`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `102,771`
- **Execution Duration:** `1710.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.91`             | `1.00`            | `0.09`                                | Moderate        | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `2.05`             | `0.26`            | `1.79`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `85.00`            | `85.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `6.00`             | `5.10`            | `0.90`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `82.08`            | `80.57`           | `1.52`                                | High            | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `82.08`            | `80.57`           | `1.52`                                | High            | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.91 - 1.00| = 0.09$
- **Entropy Error:** $|2.05 - 0.26| = 1.79$
- **Impact Error:** $|85.00 - 85.00| = 0.00$
- **Cost Error:** $|6.00 - 5.10| = 0.90$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.91 \times 85.0 + 0.5 \times 1.5 - 0.3 \times 2.05 - 6.00 + 10.60 = 82.08$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 85.0 + 0.5 \times 1.5 - 0.3 \times 0.26 - 5.10 = 80.57$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 85.0 + 0.5 \times 1.5 - 0.3 \times 0.26 - 5.10 = 80.57$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.52$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.7` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797787826-ANA-G4N` executed with minimal error ($p\_success\_error = 0.09$, $cost\_error = 0.90$). The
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
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 7 changed file(s).

- Changed files checked: 7
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
