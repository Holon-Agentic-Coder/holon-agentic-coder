# Plan Calibration Report: P-1797782016-ANA-G4N

- **Plan Reference:** [`plans/I-1797781764-hac-calibrate-end-time/P-1797782016-ANA-G4N.md`](P-1797782016-ANA-G4N.md)
- **Execution ID:** `E-1797782230-ANA-G4N`
- **Execution Branch:** `I-1797781764-hac-calibrate-end-time/P-1797782016-ANA-G4N/E-1797782230-ANA-G4N/_`
- **Intent Branch:** `I-1797781764-hac-calibrate-end-time/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-20T16:29:52.000Z`
- **Evaluated Commit SHA:** `6b785ba180ec9d79da2e81ccbcf1b394ee938146`
- **Base SHA:** `123c0945294a3f056b27349095fdb4c223dfe68c`
- **Merge-Base SHA:** `123c0945294a3f056b27349095fdb4c223dfe68c`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `132,340`
- **Execution Duration:** `1450.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `1.61`             | `0.35`            | `1.26`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `50.00`            | `50.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `1.50`             | `1.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `46.87`            | `43.84`           | `3.03`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `46.87`            | `43.84`           | `3.03`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|1.61 - 0.35| = 1.26$
- **Impact Error:** $|50.00 - 50.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|1.50 - 1.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 1.61 - 8.00 + 10.60 = 46.87$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 0.35 - 6.80 = 43.84$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 50.0 + 0.5 \times 1.5 - 0.3 \times 0.35 - 6.80 = 43.84$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -3.03$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.1` (2 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797782016-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 1.20$). The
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
