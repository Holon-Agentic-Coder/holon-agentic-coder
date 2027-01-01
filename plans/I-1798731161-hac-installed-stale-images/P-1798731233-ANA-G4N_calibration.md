# Plan Calibration Report: P-1798731233-ANA-G4N

- **Plan Reference:** [`plans/I-1798731161-hac-installed-stale-images/P-1798731233-ANA-G4N.md`](P-1798731233-ANA-G4N.md)
- **Execution ID:** `E-1798732351-ANA-G4N`
- **Execution Branch:** `I-1798731161-hac-installed-stale-images/P-1798731233-ANA-G4N/E-1798732351-ANA-G4N/_`
- **Intent Branch:** `I-1798731161-hac-installed-stale-images/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-31T16:25:58.000Z`
- **Evaluated Commit SHA:** `bf7cdb83503faea9d4b749077558b04aa795d67f`
- **Base SHA:** `8685bbf9c933323d556655f2529b7565eeeabae5`
- **Merge-Base SHA:** `8685bbf9c933323d556655f2529b7565eeeabae5`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `149,643`
- **Execution Duration:** `915.6s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `6.60`             | `1.88`            | `4.72`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `78.00`            | `78.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `13.50`            | `11.47`           | `2.03`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `5.00`             | `5.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `81.23`            | `68.47`           | `12.77`                               | Moderate        | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `81.23`            | `68.47`           | `12.77`                               | Moderate        | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|6.60 - 1.88| = 4.72$
- **Impact Error:** $|78.00 - 78.00| = 0.00$
- **Cost Error:** $|13.50 - 11.47| = 2.03$
- **Learning Value Error:** $|5.00 - 5.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 78.0 + 0.5 \times 5.0 - 0.3 \times 6.60 - 13.50 + 28.70 = 81.23$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 78.0 + 0.5 \times 5.0 - 0.3 \times 1.88 - 11.47 = 68.47$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 78.0 + 0.5 \times 5.0 - 0.3 \times 1.88 - 11.47 = 68.47$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -12.77$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `6.1` (12 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1798731233-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 2.03$). The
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
comment(s) across 18 changed file(s).

- Changed files checked: 18
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
