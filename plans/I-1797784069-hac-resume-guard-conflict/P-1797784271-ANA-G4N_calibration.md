# Plan Calibration Report: P-1797784271-ANA-G4N

- **Plan Reference:** [`plans/I-1797784069-hac-resume-guard-conflict/P-1797784271-ANA-G4N.md`](P-1797784271-ANA-G4N.md)
- **Execution ID:** `E-1797784580-ANA-G4N`
- **Execution Branch:** `I-1797784069-hac-resume-guard-conflict/P-1797784271-ANA-G4N/E-1797784580-ANA-G4N/_`
- **Intent Branch:** `I-1797784069-hac-resume-guard-conflict/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T17:39:09.000Z`
- **Evaluated Commit SHA:** `f09b10ff2bfb00a93eff5dc7a425c231374f7334`
- **Base SHA:** `890cf5dbbde0d45d0bf9bb62c056d72de62c0079`
- **Merge-Base SHA:** `890cf5dbbde0d45d0bf9bb62c056d72de62c0079`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `182,461`
- **Execution Duration:** `1487.8s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.85`             | `1.00`            | `0.15`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.32`             | `1.35`            | `1.97`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `49.00`            | `49.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `10.00`            | `8.50`            | `1.50`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.50`             | `4.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `43.50`            | `42.35`           | `1.15`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `43.50`            | `42.35`           | `1.15`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.85 - 1.00| = 0.15$
- **Entropy Error:** $|3.32 - 1.35| = 1.97$
- **Impact Error:** $|49.00 - 49.00| = 0.00$
- **Cost Error:** $|10.00 - 8.50| = 1.50$
- **Learning Value Error:** $|4.50 - 4.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.85 \times 49.0 + 0.5 \times 4.5 - 0.3 \times 3.32 - 10.00 + 10.60 = 43.50$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 49.0 + 0.5 \times 4.5 - 0.3 \times 1.35 - 8.50 = 42.35$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 49.0 + 0.5 \times 4.5 - 0.3 \times 1.35 - 8.50 = 42.35$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -1.15$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.4` (4 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797784271-ANA-G4N` executed with minimal error ($p\_success\_error = 0.15$, $cost\_error = 1.50$). The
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
- **Scoped reviews:** `1`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 9 changed file(s).

- Changed files checked: 9
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
