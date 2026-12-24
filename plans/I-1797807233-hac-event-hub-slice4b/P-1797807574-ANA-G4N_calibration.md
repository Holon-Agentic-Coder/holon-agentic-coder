# Plan Calibration Report: P-1797807574-ANA-G4N

- **Plan Reference:** [`plans/I-1797807233-hac-event-hub-slice4b/P-1797807574-ANA-G4N.md`](P-1797807574-ANA-G4N.md)
- **Execution ID:** `E-1797807835-ANA-G4N`
- **Execution Branch:** `I-1797807233-hac-event-hub-slice4b/P-1797807574-ANA-G4N/E-1797807835-ANA-G4N/_`
- **Intent Branch:** `I-1797807233-hac-event-hub-slice4b/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T23:57:26.000Z`
- **Evaluated Commit SHA:** `aa2a122dea8a632d5dccf5fe033f218f99369f6a`
- **Base SHA:** `371d5843cc12db7475d9aa1e9259be332764003a`
- **Merge-Base SHA:** `371d5843cc12db7475d9aa1e9259be332764003a`
- **Merged Commits:** `3`
- **Patch Size Base:** `target_merge_base` (merge-base `371d5843cc12db7475d9aa1e9259be332764003a` with the target
  branch)
- **Actual Tokens:** `353,193`
- **Execution Duration:** `1517.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.86`             | `1.00`            | `0.14`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.71`             | `1.52`            | `6.19`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `82.00`            | `82.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `3.00`             | `3.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `55.62`            | `62.64`           | `7.02`                                | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `55.62`            | `62.64`           | `7.02`                                | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.86 - 1.00| = 0.14$
- **Entropy Error:** $|7.71 - 1.52| = 6.19$
- **Impact Error:** $|82.00 - 82.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|3.00 - 3.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.86 \times 82.0 + 0.5 \times 3.0 - 0.3 \times 7.71 - 24.00 + 9.91 = 55.62$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 82.0 + 0.5 \times 3.0 - 0.3 \times 1.52 - 20.40 = 62.64$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 82.0 + 0.5 \times 3.0 - 0.3 \times 1.52 - 20.40 = 62.64$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +7.02$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `4.9` (6 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797807574-ANA-G4N` executed with minimal error ($p\_success\_error = 0.14$, $cost\_error = 3.60$). The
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
- **Non-defect churn (target merge):** `1`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `2` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 11 changed file(s).

- Changed files checked: 11
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
