# Plan Calibration Report: P-1796336814-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796336788-hac-zero-silent-except-pass/P-1796336814-ANA-G4N.md`](P-1796336814-ANA-G4N.md)
- **Execution ID:** `E-1796337039-ANA-G4N`
- **Execution Branch:** `I-1796336788-hac-zero-silent-except-pass/P-1796336814-ANA-G4N/E-1796337039-ANA-G4N/_`
- **Intent Branch:** `I-1796336788-hac-zero-silent-except-pass/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T23:10:11.000Z`
- **Evaluated Commit SHA:** `076857ad8921408fd2616234c2230f2e1e85f703`
- **Base SHA:** `063d0f67dca877d5588ebf1766a39824c7f1c814`
- **Merge-Base SHA:** `063d0f67dca877d5588ebf1766a39824c7f1c814`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `063d0f67dca877d5588ebf1766a39824c7f1c814` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.88`             | `1.00`            | `0.12`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `5.10`             | `0.42`            | `4.68`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `80.00`            | `80.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `20.00`            | `17.00`           | `3.00`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `50.12`            | `64.12`           | `14.00`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `50.12`            | `64.12`           | `14.00`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.88 - 1.00| = 0.12$
- **Entropy Error:** $|5.10 - 0.42| = 4.68$
- **Impact Error:** $|80.00 - 80.00| = 0.00$
- **Cost Error:** $|20.00 - 17.00| = 3.00$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.88 \times 80.0 + 0.5 \times 2.5 - 0.3 \times 5.10 - 20.00 = 50.12$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 80.0 + 0.5 \times 2.5 - 0.3 \times 0.42 - 17.00 = 64.12$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 80.0 + 0.5 \times 2.5 - 0.3 \times 0.42 - 17.00 = 64.12$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +14.00$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.3` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796336814-ANA-G4N` executed with minimal error ($p\_success\_error = 0.12$, $cost\_error = 3.00$). The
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
- **Approval carry-overs:** `2`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 1 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 1
- Removed comments (not '# why:'): 0
