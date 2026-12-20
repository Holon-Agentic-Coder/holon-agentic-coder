# Plan Calibration Report: P-1797807643-ANA-G4N

- **Plan Reference:** [`plans/I-1797807589-hac-local-suite-docs/P-1797807643-ANA-G4N.md`](P-1797807643-ANA-G4N.md)
- **Execution ID:** `E-1797807784-ANA-G4N`
- **Execution Branch:** `I-1797807589-hac-local-suite-docs/P-1797807643-ANA-G4N/E-1797807784-ANA-G4N/_`
- **Intent Branch:** `I-1797807589-hac-local-suite-docs/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T23:21:58.000Z`
- **Evaluated Commit SHA:** `2bd5754b2505da17045d81e015061627c4c74b27`
- **Base SHA:** `7d5bbe79192865a1fa1955e520fe30d65c492940`
- **Merge-Base SHA:** `7d5bbe79192865a1fa1955e520fe30d65c492940`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `7d5bbe79192865a1fa1955e520fe30d65c492940` with the target
  branch)
- **Actual Tokens:** `116,331`
- **Execution Duration:** `464.7s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction          |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :---------------------- |
| **$P(\text{success})$**                            | `0.96`             | `1.00`            | `0.04`                                | High (≤ 0.05)   | Slight Underconfidence  |
| **Entropy ($\Delta S$)**                           | `1.20`             | `0.16`            | `1.04`                                | Moderate        | Overestimated Risk      |
| **Impact**                                         | `22.00`            | `22.00`           | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Cost**                                           | `2.00`             | `1.70`            | `0.30`                                | High (≤ 1.0)    | Highly Accurate         |
| **Learning Value**                                 | `1.00`             | `1.00`            | `0.00`                                | Exact           | Perfectly Calibrated    |
| **Expected Value — Clean (without bugs)**          | `29.17`            | `20.75`           | `8.42`                                | Moderate        | Optimistic Overestimate |
| **Expected Value — Observed (with bugs included)** | `29.17`            | `20.75`           | `8.42`                                | Moderate        | Optimistic Overestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty            |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.96 - 1.00| = 0.04$
- **Entropy Error:** $|1.20 - 0.16| = 1.04$
- **Impact Error:** $|22.00 - 22.00| = 0.00$
- **Cost Error:** $|2.00 - 1.70| = 0.30$
- **Learning Value Error:** $|1.00 - 1.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.96 \times 22.0 + 0.5 \times 1.0 - 0.3 \times 1.20 - 2.00 + 9.91 = 29.17$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 22.0 + 0.5 \times 1.0 - 0.3 \times 0.16 - 1.70 = 20.75$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 22.0 + 0.5 \times 1.0 - 0.3 \times 0.16 - 1.70 = 20.75$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -8.42$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `0.4` (1 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797807643-ANA-G4N` executed with minimal error ($p\_success\_error = 0.04$, $cost\_error = 0.30$). The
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
comment(s) across 6 changed file(s).

- Changed files checked: 6
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
