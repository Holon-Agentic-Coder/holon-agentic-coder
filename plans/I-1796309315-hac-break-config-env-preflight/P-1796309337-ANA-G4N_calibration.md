# Plan Calibration Report: P-1796309337-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796309315-hac-break-config-env-preflight/P-1796309337-ANA-G4N.md`](P-1796309337-ANA-G4N.md)
- **Execution ID:** `E-1796309609-ANA-G4N`
- **Execution Branch:** `I-1796309315-hac-break-config-env-preflight/P-1796309337-ANA-G4N/E-1796309609-ANA-G4N/_`
- **Intent Branch:** `I-1796309315-hac-break-config-env-preflight/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T15:35:17.000Z`
- **Evaluated Commit SHA:** `22f65cccc827220dfadd220d596650b71343ba88`
- **Base SHA:** `6081758858a7477e2e307e3749622b3baa22c27e`
- **Merge-Base SHA:** `6081758858a7477e2e307e3749622b3baa22c27e`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.84`             | `1.00`            | `0.16`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.19`             | `0.59`            | `2.60`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `65.00`            | `65.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `11.00`            | `9.35`            | `1.65`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.00`             | `2.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `43.64`            | `56.47`           | `12.83`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `43.64`            | `56.47`           | `12.83`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.84 - 1.00| = 0.16$
- **Entropy Error:** $|3.19 - 0.59| = 2.60$
- **Impact Error:** $|65.00 - 65.00| = 0.00$
- **Cost Error:** $|11.00 - 9.35| = 1.65$
- **Learning Value Error:** $|2.00 - 2.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.84 \times 65.0 + 0.5 \times 2.0 - 0.3 \times 3.19 - 11.00 = 43.64$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 65.0 + 0.5 \times 2.0 - 0.3 \times 0.59 - 9.35 = 56.47$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 65.0 + 0.5 \times 2.0 - 0.3 \times 0.59 - 9.35 = 56.47$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +12.83$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.8` (5 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796309337-ANA-G4N` executed with minimal error ($p\_success\_error = 0.16$, $cost\_error = 1.65$). The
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
